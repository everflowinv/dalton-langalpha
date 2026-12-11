"""Database access layer for Dalton autonomy watch state, signals, and preflight logs (d006)."""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any, Optional

import psycopg
from fastapi import HTTPException
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src.server.database.pool import get_db_connection

HOME_WORKSPACE_SENTINEL = uuid.UUID("00000000-0000-0000-0000-000000000000")

# Per-automation consecutive preflight-timeout counts live in this JSON object
# inside ``dalton_watch_state.state``. Full-document replaces must keep the key
# from the stored row; only the atomic helpers below may change it.
PREFLIGHT_TIMEOUT_STREAKS_KEY = "preflight_timeout_streaks"

_COMPANY_WATCH_STATE_UPSERT_SQL = (
    "INSERT INTO dalton_watch_state (workspace_id, ticker, state, updated_at) "
    "VALUES (%s, %s, %s, NOW()) "
    "ON CONFLICT (workspace_id) DO UPDATE "
    "SET ticker = EXCLUDED.ticker, "
    "state = (EXCLUDED.state - 'preflight_timeout_streaks') || "
    "jsonb_build_object('preflight_timeout_streaks', "
    "COALESCE(dalton_watch_state.state->'preflight_timeout_streaks', '{}'::jsonb)), "
    "updated_at = NOW() "
    "RETURNING workspace_id, ticker, state, updated_at"
)

# One statement owns the count, the cycle start, and the reminded flag.
# A cycle starts when the count goes from 0 to 1. The same statement also
# fills cycle_started_at when the stored entry is a legacy bare integer or an
# object whose cycle_started_at is null or blank. That backfill writes NOW(),
# clears reminded, and keeps the incremented count. A later bump keeps a
# cycle that is already set, and keeps reminded.
_BUMP_PREFLIGHT_TIMEOUT_STREAK_SQL = (
    "INSERT INTO dalton_watch_state (workspace_id, ticker, state, updated_at) "
    "VALUES (%s, %s, jsonb_build_object('preflight_timeout_streaks', "
    "jsonb_build_object(%s::text, jsonb_build_object("
    "'streak', 1, 'cycle_started_at', to_jsonb(NOW()), 'reminded', false))), NOW()) "
    "ON CONFLICT (workspace_id) DO UPDATE "
    "SET state = jsonb_set("
    "COALESCE(dalton_watch_state.state, '{}'::jsonb), "
    "'{preflight_timeout_streaks}', "
    "COALESCE(dalton_watch_state.state->'preflight_timeout_streaks', '{}'::jsonb) "
    "|| jsonb_build_object(%s::text, jsonb_build_object("
    "'streak', (CASE "
    "WHEN jsonb_typeof(COALESCE(dalton_watch_state.state->'preflight_timeout_streaks'->%s, 'null'::jsonb)) = 'object' "
    "THEN COALESCE((dalton_watch_state.state->'preflight_timeout_streaks'->%s->>'streak')::int, 0) "
    "WHEN jsonb_typeof(COALESCE(dalton_watch_state.state->'preflight_timeout_streaks'->%s, 'null'::jsonb)) = 'number' "
    "THEN COALESCE((dalton_watch_state.state->'preflight_timeout_streaks'->>%s)::int, 0) "
    "ELSE 0 END) + 1, "
    "'cycle_started_at', CASE "
    "WHEN (CASE "
    "WHEN jsonb_typeof(COALESCE(dalton_watch_state.state->'preflight_timeout_streaks'->%s, 'null'::jsonb)) = 'object' "
    "THEN COALESCE((dalton_watch_state.state->'preflight_timeout_streaks'->%s->>'streak')::int, 0) "
    "WHEN jsonb_typeof(COALESCE(dalton_watch_state.state->'preflight_timeout_streaks'->%s, 'null'::jsonb)) = 'number' "
    "THEN COALESCE((dalton_watch_state.state->'preflight_timeout_streaks'->>%s)::int, 0) "
    "ELSE 0 END) = 0 THEN to_jsonb(NOW()) "
    "WHEN jsonb_typeof(COALESCE(dalton_watch_state.state->'preflight_timeout_streaks'->%s, 'null'::jsonb)) = 'object' "
    "AND NULLIF(btrim(dalton_watch_state.state->'preflight_timeout_streaks'->%s->>'cycle_started_at'), '') IS NOT NULL "
    "THEN dalton_watch_state.state->'preflight_timeout_streaks'->%s->'cycle_started_at' "
    "ELSE to_jsonb(NOW()) END, "
    "'reminded', CASE "
    "WHEN (CASE "
    "WHEN jsonb_typeof(COALESCE(dalton_watch_state.state->'preflight_timeout_streaks'->%s, 'null'::jsonb)) = 'object' "
    "THEN COALESCE((dalton_watch_state.state->'preflight_timeout_streaks'->%s->>'streak')::int, 0) "
    "WHEN jsonb_typeof(COALESCE(dalton_watch_state.state->'preflight_timeout_streaks'->%s, 'null'::jsonb)) = 'number' "
    "THEN COALESCE((dalton_watch_state.state->'preflight_timeout_streaks'->>%s)::int, 0) "
    "ELSE 0 END) = 0 THEN false "
    "WHEN jsonb_typeof(COALESCE(dalton_watch_state.state->'preflight_timeout_streaks'->%s, 'null'::jsonb)) = 'object' "
    "AND NULLIF(btrim(dalton_watch_state.state->'preflight_timeout_streaks'->%s->>'cycle_started_at'), '') IS NOT NULL "
    "THEN COALESCE((dalton_watch_state.state->'preflight_timeout_streaks'->%s->>'reminded')::boolean, false) "
    "ELSE false END)), true), "
    "updated_at = NOW() "
    "RETURNING (state->'preflight_timeout_streaks'->%s->>'streak')::int AS streak"
)

_RESET_PREFLIGHT_TIMEOUT_STREAK_SQL = (
    "UPDATE dalton_watch_state "
    "SET state = jsonb_set("
    "COALESCE(state, '{}'::jsonb), "
    "'{preflight_timeout_streaks}', "
    "COALESCE(state->'preflight_timeout_streaks', '{}'::jsonb) - %s::text, "
    "true), "
    "updated_at = NOW() "
    "WHERE workspace_id = %s"
)

_MARK_PREFLIGHT_TIMEOUT_REMINDED_SQL = (
    "UPDATE dalton_watch_state "
    "SET state = jsonb_set("
    "COALESCE(state, '{}'::jsonb), "
    "ARRAY['preflight_timeout_streaks', %s, 'reminded'], "
    "'true'::jsonb, true), "
    "updated_at = NOW() "
    "WHERE workspace_id = %s "
    "AND (state->'preflight_timeout_streaks'->%s->>'cycle_started_at') = %s"
)


def _resolve_ws_uuid(workspace_id: Optional[str]) -> uuid.UUID:
    """Resolve workspace_id to UUID, using HOME_WORKSPACE_SENTINEL when empty/None/home (A10)."""
    if not workspace_id or str(workspace_id).strip().lower() == "home":
        return HOME_WORKSPACE_SENTINEL
    try:
        return uuid.UUID(str(workspace_id))
    except (ValueError, TypeError):
        return uuid.uuid5(uuid.NAMESPACE_DNS, str(workspace_id))


async def get_watch_state(workspace_id: Optional[str]) -> dict[str, Any]:
    """Return the watch state JSON for a workspace (or Home sentinel), or an empty dict."""
    ws_uuid = _resolve_ws_uuid(workspace_id)
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT workspace_id, ticker, state, updated_at
                FROM dalton_watch_state
                WHERE workspace_id = %s
                """,
                (ws_uuid,),
            )
            row = await cur.fetchone()
            if not row:
                return {}
            return dict(row.get("state") or {})


async def upsert_watch_state(
    workspace_id: Optional[str],
    ticker: Optional[str],
    state: dict[str, Any],
    *,
    subject_kind: str = "company",
    unit_id: Optional[str] = None,
) -> dict[str, Any]:
    """Create or update watch state for a workspace (or Home sentinel).

    A sector coverage unit (d027, sector layer P3) passes ``ticker=None`` with
    ``subject_kind="sector"`` and its ``unit_id`` — the row's subject identity
    is the unit, never a made-up ticker. Company writes do not touch those
    sector columns. The company conflict update keeps
    ``preflight_timeout_streaks`` from the stored row, so a full-document
    replace cannot wipe the timeout count.
    """
    ws_uuid = _resolve_ws_uuid(workspace_id)
    kind = str(subject_kind or "company").strip().lower() or "company"
    if kind == "sector":
        if not unit_id or not str(unit_id).strip():
            raise ValueError("sector watch state requires unit_id")
        if ticker:
            raise ValueError("sector watch state must not carry a ticker")
        async with get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    INSERT INTO dalton_watch_state (workspace_id, ticker, state, updated_at, unit_id, subject_kind)
                    VALUES (%s, NULL, %s, NOW(), %s::uuid, 'sector')
                    ON CONFLICT (workspace_id) DO UPDATE
                    SET ticker = EXCLUDED.ticker,
                        state = EXCLUDED.state,
                        updated_at = NOW(),
                        unit_id = EXCLUDED.unit_id,
                        subject_kind = 'sector'
                    RETURNING workspace_id, ticker, state, updated_at, unit_id, subject_kind
                    """,
                    (ws_uuid, Jsonb(state), str(unit_id).strip()),
                )
                row = await cur.fetchone()
                return dict(row) if row else {}

    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                _COMPANY_WATCH_STATE_UPSERT_SQL,
                (ws_uuid, (ticker or "HOME").upper(), Jsonb(state)),
            )
            row = await cur.fetchone()
            return dict(row) if row else {}


def _timeout_streak_key(automation_id: str) -> str:
    cleaned = str(automation_id or "").strip()
    return cleaned or "_"


async def bump_preflight_timeout_streak(
    workspace_id: Optional[str],
    automation_id: str,
    ticker: Optional[str],
) -> int:
    """Add 1 to this task's timeout streak and return the new count.

    One ``INSERT ... ON CONFLICT DO UPDATE``. The count goes from 0 to 1 in
    that same statement, which also writes ``cycle_started_at`` and clears
    ``reminded``. A legacy bare integer, or an object with an empty
    ``cycle_started_at``, gets ``NOW()`` in that same statement. The
    incremented count is kept, and ``reminded`` is cleared because the cycle
    id is new. Later bumps keep a cycle that is already set, and keep the
    reminded flag. The count is not read into Python first. A failure raises
    and does not replace the watch-state document.
    """
    ws_uuid = _resolve_ws_uuid(workspace_id)
    auto_key = _timeout_streak_key(automation_id)
    ticker_norm = (ticker or "HOME").upper()
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                _BUMP_PREFLIGHT_TIMEOUT_STREAK_SQL,
                (ws_uuid, ticker_norm, *([auto_key] * 21)),
            )
            row = await cur.fetchone()
    if not row or row.get("streak") is None:
        raise RuntimeError("preflight timeout streak bump did not return a count")
    return int(row["streak"])


async def reset_preflight_timeout_streak(
    workspace_id: Optional[str],
    automation_id: str,
) -> None:
    """Drop this task's timeout entry: count, cycle start, and reminded flag.

    No row is inserted when the workspace has no watch state. A failure raises
    and does not write a replacement document.
    """
    ws_uuid = _resolve_ws_uuid(workspace_id)
    auto_key = _timeout_streak_key(automation_id)
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                _RESET_PREFLIGHT_TIMEOUT_STREAK_SQL,
                (auto_key, ws_uuid),
            )


async def mark_preflight_timeout_reminded(
    workspace_id: Optional[str],
    automation_id: str,
    cycle_started_at: str,
) -> None:
    """Record that this timeout cycle's reminder was claimed.

    The update matches ``cycle_started_at``, so a newer cycle is left alone.
    A failure raises and does not write a replacement document.
    """
    ws_uuid = _resolve_ws_uuid(workspace_id)
    auto_key = _timeout_streak_key(automation_id)
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                _MARK_PREFLIGHT_TIMEOUT_REMINDED_SQL,
                (auto_key, ws_uuid, auto_key, str(cycle_started_at)),
            )


async def list_unwoken_signals(
    workspace_id: Optional[str],
    ticker: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Return unresolved signals that no execution has claimed yet."""
    ws_uuid = _resolve_ws_uuid(workspace_id)
    clauses = [
        "workspace_id = %s",
        "woken_execution_id IS NULL",
        "resolved_at IS NULL",
        "expired_at IS NULL",
    ]
    params: list[Any] = [ws_uuid]
    if ticker:
        clauses.append("ticker = %s")
        params.append(ticker.upper())
    where_sql = " AND ".join(clauses)
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT signal_id, workspace_id, ticker, probe, signal_key, priority,
                       summary, payload, detected_at, woken_execution_id, woken_at,
                       resolved_at, expired_at
                FROM dalton_signals
                WHERE {where_sql}
                ORDER BY detected_at ASC
                """,
                tuple(params),
            )
            rows = await cur.fetchall()
            return [_with_signal_status(dict(r)) for r in (rows or [])]


async def list_signals_claimed_by(
    execution_id: str,
    workspace_id: Optional[str],
) -> list[dict[str, Any]]:
    """Return unresolved, unexpired signals already claimed by ``execution_id``."""
    if not execution_id or not workspace_id:
        return []
    ws_uuid = _resolve_ws_uuid(workspace_id)
    exec_uuid = _signal_exec_uuid(execution_id)
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT signal_id, workspace_id, ticker, probe, signal_key, priority,
                       summary, payload, detected_at, woken_execution_id, woken_at,
                       resolved_at, expired_at
                FROM dalton_signals
                WHERE woken_execution_id = %s
                  AND workspace_id = %s
                  AND resolved_at IS NULL
                  AND expired_at IS NULL
                ORDER BY detected_at ASC
                """,
                (exec_uuid, ws_uuid),
            )
            rows = await cur.fetchall()
            return [_with_signal_status(dict(r)) for r in (rows or [])]


def _with_signal_status(row: dict[str, Any]) -> dict[str, Any]:
    """Attach canonical lifecycle ``status`` ('pending' | 'woken' | 'resolved' | 'expired') to a signal row."""
    out = dict(row)
    payload = out.get("payload") if isinstance(out.get("payload"), dict) else {}
    if out.get("resolved_at") is not None or payload.get("status") == "resolved":
        out["status"] = "resolved"
    elif out.get("expired_at") is not None or payload.get("status") == "expired":
        out["status"] = "expired"
    elif out.get("woken_execution_id") is not None or out.get("woken_at") is not None:
        out["status"] = "woken"
    else:
        out["status"] = "pending"
    return out


def _try_uuid(val: Any) -> Optional[uuid.UUID]:
    if not val:
        return None
    try:
        return uuid.UUID(str(val))
    except (ValueError, TypeError):
        return None


def _signal_exec_uuid(execution_id: str) -> uuid.UUID:
    return _try_uuid(execution_id) or uuid.uuid5(uuid.NAMESPACE_DNS, str(execution_id))


async def upsert_signal(
    *,
    workspace_id: Optional[str],
    ticker: Optional[str],
    probe: str,
    signal_key: str,
    priority: str,
    summary: str,
    payload: Optional[dict[str, Any]] = None,
) -> tuple[dict[str, Any], bool]:
    """Idempotently record a signal via atomic ``INSERT ... ON CONFLICT``; returns (row, should_wake).

    Empty/None ``workspace_id`` uses ``HOME_WORKSPACE_SENTINEL`` so Home-level signals are also
    deduplicated by Postgres ``UNIQUE (workspace_id, probe, signal_key)`` (P0H §3.2 A10).
    """
    ws_uuid = _resolve_ws_uuid(workspace_id)
    sig_id = uuid.uuid4()
    init_payload = dict(payload or {})
    init_payload.setdefault("status", "pending")
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                INSERT INTO dalton_signals (
                    signal_id, workspace_id, ticker, probe, signal_key,
                    priority, summary, payload, detected_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (workspace_id, probe, signal_key) DO UPDATE
                SET summary = EXCLUDED.summary
                RETURNING signal_id, workspace_id, ticker, probe, signal_key, priority,
                          summary, payload, detected_at, woken_execution_id, woken_at,
                          resolved_at, expired_at
                """,
                (
                    sig_id,
                    ws_uuid,
                    ticker.upper() if ticker else None,
                    probe,
                    signal_key,
                    priority,
                    summary,
                    Jsonb(init_payload),
                ),
            )
            created = await cur.fetchone()
            row_dict = _with_signal_status(dict(created)) if created else {}
            should_wake = (
                row_dict.get("woken_execution_id") is None
                and row_dict.get("resolved_at") is None
                and row_dict.get("expired_at") is None
            )
            return row_dict, should_wake


async def get_signal_by_key(
    workspace_id: Optional[str],
    probe: str,
    signal_key: str,
) -> Optional[dict[str, Any]]:
    """Fetch one signal row in ANY lifecycle state by (workspace, probe, signal_key), or None.

    Unlike ``list_pending_signals`` this sees resolved/expired rows too — a
    completion check must distinguish "already closed" from "never existed"."""
    ws_uuid = _resolve_ws_uuid(workspace_id)
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT signal_id, workspace_id, ticker, probe, signal_key, priority,
                       summary, payload, detected_at, woken_execution_id, woken_at,
                       resolved_at, expired_at
                FROM dalton_signals
                WHERE workspace_id = %s AND probe = %s AND signal_key = %s
                """,
                (ws_uuid, str(probe or "").strip(), str(signal_key or "").strip()),
            )
            row = await cur.fetchone()
            return _with_signal_status(dict(row)) if row else None


async def list_pending_signals(
    workspace_id: Optional[str] = None,
    ticker: Optional[str] = None,
) -> list[dict[str, Any]]:
    """List unresolved, non-expired signals (woken or unwoken) for a workspace/ticker."""
    clauses = ["resolved_at IS NULL", "expired_at IS NULL"]
    params: list[Any] = []
    if workspace_id:
        ws_uuid = _try_uuid(workspace_id)
        if ws_uuid:
            clauses.append("workspace_id = %s")
            params.append(ws_uuid)
    if ticker:
        clauses.append("ticker = %s")
        params.append(ticker.upper())
    where_sql = " AND ".join(clauses)
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT signal_id, workspace_id, ticker, probe, signal_key, priority,
                       summary, payload, detected_at, woken_execution_id, woken_at,
                       resolved_at, expired_at
                FROM dalton_signals
                WHERE {where_sql}
                ORDER BY detected_at DESC
                """,
                tuple(params),
            )
            rows = await cur.fetchall()
            return [_with_signal_status(dict(r)) for r in rows]


def _require_scoped_ws_uuid(workspace_id: Optional[str]) -> uuid.UUID:
    """Require a non-empty, non-Home workspace_id and resolve it to UUID."""
    cleaned = str(workspace_id or "").strip()
    if not cleaned or cleaned.lower() == "home":
        raise HTTPException(
            status_code=403,
            detail="Valid workspace_id is required to resolve signals",
        )
    ws_uuid = _resolve_ws_uuid(cleaned)
    if ws_uuid == HOME_WORKSPACE_SENTINEL:
        raise HTTPException(
            status_code=403,
            detail="Valid workspace_id is required to resolve signals",
        )
    return ws_uuid


async def claim_signals_woken(
    signal_ids: list[str],
    execution_id: str,
    *,
    workspace_id: Optional[str] = None,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Atomically claim unwoken signals (or re-claim signals already owned by ``execution_id``)."""
    ws_uuid = _require_scoped_ws_uuid(workspace_id)
    if not signal_ids:
        return []
    exec_uuid = _signal_exec_uuid(execution_id)
    sig_uuids = [u for s in signal_ids if (u := _try_uuid(s)) is not None]
    if not sig_uuids:
        return []
    conn_ctx = get_db_connection(conn) if conn is not None else get_db_connection()
    async with conn_ctx as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                UPDATE dalton_signals
                SET woken_execution_id = %s,
                    woken_at = COALESCE(woken_at, NOW()),
                    payload = COALESCE(payload, '{}'::jsonb) || '{"status": "woken"}'::jsonb
                WHERE signal_id = ANY(%s)
                  AND workspace_id = %s
                  AND (woken_execution_id IS NULL OR woken_execution_id = %s)
                  AND resolved_at IS NULL
                  AND expired_at IS NULL
                RETURNING signal_id, workspace_id, ticker, probe, signal_key, priority,
                          summary, payload, detected_at, woken_execution_id, woken_at,
                          resolved_at, expired_at
                """,
                (exec_uuid, sig_uuids, ws_uuid, exec_uuid),
            )
            rows = await cur.fetchall()
            return [_with_signal_status(dict(r)) for r in (rows or [])]


async def mark_signals_woken(
    signal_ids: list[str],
    execution_id: str,
    *,
    workspace_id: Optional[str] = None,
) -> int:
    """Stamp woken_execution_id and woken_at on the given signals (atomic claim)."""
    claimed = await claim_signals_woken(signal_ids, execution_id, workspace_id=workspace_id)
    return len(claimed)


async def release_signals_claimed_by(
    execution_id: str,
    *,
    conn: Any = None,
) -> int:
    """Release unresolved, unexpired signals still claimed by ``execution_id`` back to pending.

    ``conn`` runs the update inside the caller's transaction (settlement), so a
    failed release rolls the settlement back instead of stranding the claim.
    The execution id alone identifies the claim; the automation's current
    workspace may have changed since it claimed.
    """
    if not execution_id or not str(execution_id).strip():
        return 0
    exec_uuid = _signal_exec_uuid(execution_id)
    sql = """
        UPDATE dalton_signals
        SET woken_execution_id = NULL,
            woken_at = NULL,
            payload = COALESCE(payload, '{}'::jsonb) || '{"status": "pending"}'::jsonb
        WHERE woken_execution_id = %s
          AND resolved_at IS NULL
          AND expired_at IS NULL
        RETURNING signal_id
    """

    async def _run(c: Any) -> int:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (exec_uuid,))
            rows = await cur.fetchall()
            return len(rows or [])

    if conn is not None:
        # Inside the settlement transaction: run in a savepoint and retry once on a
        # transient error, so a single cancelled statement does not roll back (and
        # re-settle as FAILED) an execution that was merely skipped.
        for attempt in range(2):
            try:
                async with conn.transaction():
                    return await _run(conn)
            except (psycopg.errors.QueryCanceled, psycopg.OperationalError):
                if attempt == 1:
                    raise
        return 0
    async with get_db_connection() as own:
        return await _run(own)


async def verify_signal_refs_in_workspace(
    signal_refs: Optional[list[str]],
    workspace_id: Optional[str],
) -> None:
    """Verify that ``workspace_id`` is valid and every UUID in ``signal_refs`` belongs to ``workspace_id``."""
    ws_uuid = _require_scoped_ws_uuid(workspace_id)
    refs = [str(r).strip() for r in (signal_refs or []) if r and str(r).strip()]
    sig_uuids = [u for r in refs if (u := _try_uuid(r)) is not None]
    if not sig_uuids:
        return
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT signal_id, workspace_id
                FROM dalton_signals
                WHERE signal_id = ANY(%s)
                """,
                (sig_uuids,),
            )
            rows = await cur.fetchall()
    found_ws: dict[uuid.UUID, Optional[uuid.UUID]] = {}
    for r in rows or []:
        sid_raw = r.get("signal_id") if isinstance(r, dict) else r[0]
        wid_raw = r.get("workspace_id") if isinstance(r, dict) else r[1]
        sid_u = _try_uuid(sid_raw)
        if sid_u is not None:
            found_ws[sid_u] = _try_uuid(wid_raw)
    for u in sig_uuids:
        if u not in found_ws or found_ws[u] != ws_uuid:
            raise HTTPException(
                status_code=403,
                detail=f"Signal '{u}' does not belong to workspace '{workspace_id}'",
            )


async def resolve_signals(
    signal_ids: Optional[list[str]] = None,
    *,
    signal_refs: Optional[list[str]] = None,
    workspace_id: Optional[str] = None,
    ticker: Optional[str] = None,
    probe: Optional[str] = None,
    resolved_by: Optional[str] = None,
    resolution_note: Optional[str] = None,
    execution_id: Optional[str] = None,
) -> int:
    """Mark signals as resolved by UUID, signal_key / ref suffix, or woken_execution_id (G4.2)."""
    ws_uuid = _require_scoped_ws_uuid(workspace_id)
    refs = list(signal_ids or []) + list(signal_refs or [])
    refs = [str(r).strip() for r in refs if r and str(r).strip()]
    exec_uuid = _try_uuid(execution_id)
    if not refs and exec_uuid is None:
        return 0

    sig_uuids: list[uuid.UUID] = []
    key_refs: list[str] = []
    for ref in refs:
        u = _try_uuid(ref)
        if u is not None:
            sig_uuids.append(u)
        else:
            key_refs.append(ref)

    patch_obj: dict[str, Any] = {"status": "resolved"}
    if resolved_by:
        patch_obj["resolved_by"] = str(resolved_by)
    if resolution_note and str(resolution_note).strip():
        patch_obj["resolution_note"] = str(resolution_note).strip()

    total_updated = 0
    async with get_db_connection() as conn:
        async with conn.cursor() as cur:
            if sig_uuids:
                await cur.execute(
                    """
                    SELECT signal_id, workspace_id
                    FROM dalton_signals
                    WHERE signal_id = ANY(%s)
                    """,
                    (sig_uuids,),
                )
                rows = await cur.fetchall()
                found_ws: dict[uuid.UUID, Optional[uuid.UUID]] = {}
                for r in rows or []:
                    sid_raw = r.get("signal_id") if isinstance(r, dict) else r[0]
                    wid_raw = r.get("workspace_id") if isinstance(r, dict) else r[1]
                    sid_u = _try_uuid(sid_raw)
                    if sid_u is not None:
                        found_ws[sid_u] = _try_uuid(wid_raw)
                for u in sig_uuids:
                    if u not in found_ws or found_ws[u] != ws_uuid:
                        raise HTTPException(
                            status_code=403,
                            detail=f"Signal '{u}' does not belong to workspace '{workspace_id}'",
                        )

                await cur.execute(
                    """
                    UPDATE dalton_signals
                    SET resolved_at = NOW(),
                        payload = COALESCE(payload, '{}'::jsonb) || %s::jsonb
                    WHERE signal_id = ANY(%s)
                      AND workspace_id = %s
                      AND resolved_at IS NULL
                    """,
                    (Jsonb(patch_obj), sig_uuids, ws_uuid),
                )
                total_updated += cur.rowcount or 0

            for kref in key_refs:
                scope_clauses = ["resolved_at IS NULL", "workspace_id = %s"]
                params: list[Any] = [Jsonb(patch_obj), ws_uuid]
                if ticker:
                    scope_clauses.append("ticker = %s")
                    params.append(ticker.upper())
                if probe and str(probe).strip():
                    scope_clauses.append("probe = %s")
                    params.append(str(probe).strip())
                scope_clauses.append(
                    "(signal_key = %s OR signal_key LIKE %s OR signal_key LIKE %s "
                    "OR payload->>'id' = %s OR payload->>'accession_number' = %s OR payload->>'doc_id' = %s)"
                )
                params.extend([kref, f"%:{kref}", f"%:{kref}:%", kref, kref, kref])
                where_sql = " AND ".join(scope_clauses)
                await cur.execute(
                    f"""
                    UPDATE dalton_signals
                    SET resolved_at = NOW(),
                        payload = COALESCE(payload, '{{}}'::jsonb) || %s::jsonb
                    WHERE {where_sql}
                    """,
                    tuple(params),
                )
                total_updated += cur.rowcount or 0

            if exec_uuid is not None:
                await cur.execute(
                    """
                    UPDATE dalton_signals
                    SET resolved_at = NOW(),
                        payload = COALESCE(payload, '{}'::jsonb) || %s::jsonb
                    WHERE woken_execution_id = %s
                      AND workspace_id = %s
                      AND resolved_at IS NULL
                    """,
                    (Jsonb(patch_obj), exec_uuid, ws_uuid),
                )
                total_updated += cur.rowcount or 0

    return total_updated


async def expire_old_signals(
    cur: Any = None,
    *,
    max_age_days: int = 7,
    workspace_id: Optional[str] = None,
    system_maintenance: bool = False,
) -> list[dict[str, Any]]:
    """Mark unresolved signals older than ``max_age_days`` (default 7d) as expired (G4.2)."""
    import inspect

    days = max(1, int(max_age_days))
    cleaned_ws = str(workspace_id or "").strip()
    if (not cleaned_ws or cleaned_ws.lower() == "home") and not system_maintenance:
        raise ValueError("workspace_id is required unless system_maintenance=True")
    ws_uuid = _resolve_ws_uuid(cleaned_ws) if (cleaned_ws and cleaned_ws.lower() != "home") else None
    if ws_uuid is None and not system_maintenance:
        raise ValueError("workspace_id is required unless system_maintenance=True")

    async def _run_with_cursor(c: Any) -> list[dict[str, Any]]:
        if ws_uuid is not None:
            sql = """
                UPDATE dalton_signals
                SET expired_at = NOW(),
                    payload = COALESCE(payload, '{}'::jsonb) || '{"status": "expired"}'::jsonb
                WHERE resolved_at IS NULL
                  AND expired_at IS NULL
                  AND workspace_id = %s
                  AND detected_at < NOW() - (%s * INTERVAL '1 day')
                RETURNING signal_id, workspace_id, ticker, probe, signal_key, priority,
                          summary, payload, detected_at, woken_execution_id, woken_at,
                          resolved_at, expired_at
            """
            params: tuple[Any, ...] = (ws_uuid, days)
        else:
            sql = """
                UPDATE dalton_signals
                SET expired_at = NOW(),
                    payload = COALESCE(payload, '{}'::jsonb) || '{"status": "expired"}'::jsonb
                WHERE resolved_at IS NULL
                  AND expired_at IS NULL
                  AND detected_at < NOW() - (%s * INTERVAL '1 day')
                RETURNING signal_id, workspace_id, ticker, probe, signal_key, priority,
                          summary, payload, detected_at, woken_execution_id, woken_at,
                          resolved_at, expired_at
            """
            params = (days,)

        exec_res = c.execute(sql, params)
        if inspect.isawaitable(exec_res):
            await exec_res
        fetch_res = c.fetchall()
        rows = await fetch_res if inspect.isawaitable(fetch_res) else fetch_res
        out: list[dict[str, Any]] = []
        for r in rows or []:
            d = dict(r) if isinstance(r, dict) else {"signal_id": str(r[0])}
            d["status"] = "expired"
            out.append(d)
        return out

    if cur is not None:
        return await _run_with_cursor(cur)

    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as db_cur:
            return await _run_with_cursor(db_cur)


async def insert_preflight_log(
    *,
    automation_id: Optional[str],
    automation_execution_id: Optional[str],
    workspace_id: Optional[str],
    decision: str,
    reason: Optional[str],
    signals: Optional[list[dict[str, Any]]] = None,
    wake_context: Optional[str] = None,
) -> dict[str, Any]:
    """Record a preflight check outcome in dalton_preflight_log."""
    auto_uuid = uuid.UUID(str(automation_id)) if automation_id else None
    exec_uuid = uuid.UUID(str(automation_execution_id)) if automation_execution_id else None
    ws_uuid = uuid.UUID(str(workspace_id)) if workspace_id else None
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                INSERT INTO dalton_preflight_log (
                    automation_id, automation_execution_id, workspace_id,
                    decision, reason, signals, wake_context, checked_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                RETURNING log_id, automation_id, automation_execution_id, workspace_id,
                          decision, reason, signals, wake_context, checked_at
                """,
                (
                    auto_uuid,
                    exec_uuid,
                    ws_uuid,
                    decision,
                    reason,
                    Jsonb(signals or []),
                    wake_context,
                ),
            )
            row = await cur.fetchone()
            return dict(row) if row else {}


async def _get_latest_preflight_wake_row(
    automation_execution_id: Optional[str],
    *,
    conn: Any = None,
) -> Optional[dict[str, Any]]:
    """Return the latest ``decision = 'wake'`` row for ``automation_execution_id``."""
    if not automation_execution_id:
        return None
    try:
        exec_uuid = uuid.UUID(str(automation_execution_id))
    except (ValueError, TypeError):
        return None
    async with get_db_connection(conn) as owned:
        async with owned.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT wake_context, signals
                FROM dalton_preflight_log
                WHERE automation_execution_id = %s
                  AND decision = 'wake'
                ORDER BY checked_at DESC, log_id DESC
                LIMIT 1
                """,
                (exec_uuid,),
            )
            row = await cur.fetchone()
            return dict(row) if row else None


# DALTON-HOOK(preflight): restore persisted wake directive for handed-off/refired executions
async def get_preflight_wake_context(
    automation_execution_id: Optional[str],
    *,
    conn: Any = None,
) -> Optional[str]:
    """Return the latest ``wake_context`` logged for a waking execution.

    ``None`` means no wake was logged for this execution (preflight never ran
    to a wake); ``""`` means it woke without context. A resumed execution uses
    the difference to decide whether preflight still has to run, since running
    it twice would claim one-shot signals a second time.
    """
    row = await _get_latest_preflight_wake_row(automation_execution_id, conn=conn)
    if not row:
        return None
    val = row.get("wake_context")
    return str(val) if val is not None else ""


def _extract_degraded_sources_from_signals(raw_signals: Any) -> list[str]:
    """Extract raw ``degraded_sources`` strings from a preflight log ``signals`` JSONB value."""
    if isinstance(raw_signals, str):
        try:
            raw_signals = json.loads(raw_signals)
        except ValueError:
            return []
    if not isinstance(raw_signals, list):
        return []
    sources: list[str] = []
    for entry in raw_signals:
        if not isinstance(entry, dict):
            continue
        raw_list = entry.get("degraded_sources")
        if not isinstance(raw_list, (list, tuple)):
            continue
        sources.extend(item for item in raw_list if isinstance(item, str))
    return sources


async def get_preflight_wake_degraded_sources(
    automation_execution_id: Optional[str],
    *,
    conn: Any = None,
) -> list[str]:
    """Return ``degraded_sources`` logged on the latest wake for ``automation_execution_id``."""
    row = await _get_latest_preflight_wake_row(automation_execution_id, conn=conn)
    if not row:
        return []
    return _extract_degraded_sources_from_signals(row.get("signals"))


async def list_preflight_logs(
    *,
    workspace_id: Optional[str] = None,
    since: Optional[datetime] = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Query preflight logs since a given timestamp."""
    clauses: list[str] = []
    params: list[Any] = []
    if workspace_id:
        clauses.append("workspace_id = %s")
        params.append(uuid.UUID(str(workspace_id)))
    if since:
        clauses.append("checked_at >= %s")
        params.append(since)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT log_id, automation_id, automation_execution_id, workspace_id,
                       decision, reason, signals, checked_at
                FROM dalton_preflight_log
                {where_sql}
                ORDER BY checked_at DESC
                LIMIT %s
                """,
                tuple(params),
            )
            rows = await cur.fetchall()
            return [dict(r) for r in rows]


async def list_signals_since(
    since: datetime,
    workspace_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    """List signals detected since ``since``."""
    clauses = ["detected_at >= %s"]
    params: list[Any] = [since]
    if workspace_id:
        clauses.append("workspace_id = %s")
        params.append(uuid.UUID(str(workspace_id)))
    where_sql = " AND ".join(clauses)
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT signal_id, workspace_id, ticker, probe, signal_key, priority,
                       summary, payload, detected_at, woken_execution_id, woken_at, resolved_at
                FROM dalton_signals
                WHERE {where_sql}
                ORDER BY detected_at DESC
                """,
                tuple(params),
            )
            rows = await cur.fetchall()
            return [dict(r) for r in rows]
