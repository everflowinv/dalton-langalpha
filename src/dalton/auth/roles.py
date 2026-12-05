"""Database operations for ``dalton_user_roles`` and ``dalton_credential_holder``.

Implements last-admin protection (refusing demotion or deletion when only 1 active
admin remains) under transactional row locks.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import Any, Literal

from fastapi import HTTPException
from psycopg.rows import dict_row

from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

RoleTier = Literal["admin", "internal", "external"]
VALID_ROLE_TIERS: frozenset[str] = frozenset({"admin", "internal", "external"})
VALID_INITIAL_MEMBER_TIERS: frozenset[str] = frozenset({"internal", "external"})
VALID_ROLE_AUDIT_ACTIONS: frozenset[str] = frozenset(
    {
        "env_import",
        "bootstrap",
        "invite_redeem",
        "member_seed",
        "set_tier",
        "remove_member",
        "cli_grant",
    }
)

LAST_ADMIN_PROTECTED_DETAIL = (
    "Cannot demote or remove the last remaining administrator"
)
CREDENTIAL_HOLDER_PROTECTED_DETAIL = (
    "Cannot demote or remove the current team credential holder; transfer credential holder first"
)


class LastAdminProtectedError(HTTPException):
    """Raised (HTTP 409) when a write would leave zero active administrators."""

    def __init__(self, detail: str = LAST_ADMIN_PROTECTED_DETAIL) -> None:
        super().__init__(status_code=409, detail=detail)


class CredentialHolderProtectedError(HTTPException):
    """Raised (HTTP 409) when attempting to demote or remove the active credential holder."""

    def __init__(self, detail: str = CREDENTIAL_HOLDER_PROTECTED_DETAIL) -> None:
        super().__init__(status_code=409, detail=detail)


def _invalidate_credentials_cache() -> None:
    try:
        from src.dalton.credentials import invalidate_local_credential_cache

        invalidate_local_credential_cache()
    except Exception:
        pass


def _invalidate_role_caches(user_id: str | None = None) -> None:
    _invalidate_credentials_cache()
    try:
        from src.dalton.access_tiers import invalidate_role_cache

        invalidate_role_cache(user_id)
    except Exception:
        pass
    try:
        from src.dalton.invites import invalidate_team_members_cache

        invalidate_team_members_cache()
    except Exception:
        pass


async def _notify_roles_changed(user_id: str | None = None, *, publish: bool = True) -> None:
    _invalidate_role_caches(user_id)
    if not publish:
        return
    try:
        from src.dalton.access_tiers import publish_user_roles_changed

        await publish_user_roles_changed(user_id)
    except Exception:
        pass


async def get_owner_tier_row(
    user_id: str,
    *,
    conn: Any = None,
) -> tuple[RoleTier | None, str, bool]:
    """Single-query ``users LEFT JOIN dalton_user_roles`` lookup for owner classification.

    Returns ``(role_tier_or_none, normalized_email, user_row_exists)``.
    Database exceptions propagate to callers so they can fail closed to ``'unknown'``.
    """
    uid = str(user_id or "").strip()
    if not uid:
        return None, "", False
    sql = """
        SELECT
            u.user_id,
            LOWER(BTRIM(COALESCE(u.email, ''))) AS email,
            r.tier
        FROM users u
        LEFT JOIN dalton_user_roles r ON r.user_id = u.user_id
        WHERE u.user_id = %s
    """
    if conn is not None:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (uid,))
            row = await cur.fetchone()
    else:
        async with get_db_connection() as db_conn:
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(sql, (uid,))
                row = await cur.fetchone()
    if not isinstance(row, Mapping):
        return None, "", False
    raw_tier = row.get("tier")
    tier = raw_tier.strip().lower() if isinstance(raw_tier, str) else ""
    valid_tier: RoleTier | None = tier if tier in VALID_ROLE_TIERS else None  # type: ignore[assignment]
    norm_email = str(row.get("email") or "").strip().lower()
    return valid_tier, norm_email, True


async def get_owner_tier_rows_batch(
    user_ids: Iterable[str],
    *,
    conn: Any = None,
) -> dict[str, tuple[RoleTier | None, str]]:
    """Batch ``users LEFT JOIN dalton_user_roles`` lookup for owner classification."""
    cleaned = sorted({str(u or "").strip() for u in user_ids if str(u or "").strip()})
    if not cleaned:
        return {}
    sql = """
        SELECT
            u.user_id,
            LOWER(BTRIM(COALESCE(u.email, ''))) AS email,
            r.tier
        FROM users u
        LEFT JOIN dalton_user_roles r ON r.user_id = u.user_id
        WHERE u.user_id = ANY(%s::text[])
    """
    if conn is not None:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (cleaned,))
            rows = await cur.fetchall()
    else:
        async with get_db_connection() as db_conn:
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(sql, (cleaned,))
                rows = await cur.fetchall()
    out: dict[str, tuple[RoleTier | None, str]] = {}
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        uid = str(row.get("user_id") or "").strip()
        if not uid:
            continue
        raw_tier = row.get("tier")
        tier = raw_tier.strip().lower() if isinstance(raw_tier, str) else ""
        valid_tier: RoleTier | None = tier if tier in VALID_ROLE_TIERS else None  # type: ignore[assignment]
        norm_email = str(row.get("email") or "").strip().lower()
        out[uid] = (valid_tier, norm_email)
    return out


async def get_user_role(user_id: str, *, conn: Any = None) -> RoleTier | None:
    """Return the ``tier`` for ``user_id`` from ``dalton_user_roles``, or ``None``."""
    uid = str(user_id or "").strip()
    if not uid:
        return None
    if conn is not None:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT tier FROM dalton_user_roles WHERE user_id = %s",
                (uid,),
            )
            row = await cur.fetchone()
    else:
        async with get_db_connection() as db_conn:
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT tier FROM dalton_user_roles WHERE user_id = %s",
                    (uid,),
                )
                row = await cur.fetchone()
    if not isinstance(row, Mapping):
        return None
    raw_tier = row.get("tier")
    if not isinstance(raw_tier, str):
        return None
    tier = raw_tier.strip().lower()
    if tier in VALID_ROLE_TIERS:
        return tier  # type: ignore[return-value]
    return None


async def get_user_roles_batch(
    user_ids: Iterable[str],
    *,
    conn: Any = None,
) -> dict[str, RoleTier]:
    """Batch-read ``dalton_user_roles.tier`` for ``user_ids`` in a single async query."""
    cleaned = sorted({str(u or "").strip() for u in user_ids if str(u or "").strip()})
    if not cleaned:
        return {}
    sql = "SELECT user_id, tier FROM dalton_user_roles WHERE user_id = ANY(%s)"
    if conn is not None:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (cleaned,))
            rows = await cur.fetchall()
    else:
        async with get_db_connection() as db_conn:
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(sql, (cleaned,))
                rows = await cur.fetchall()
    out: dict[str, RoleTier] = {}
    for row in rows or []:
        if not row:
            continue
        uid = str(row.get("user_id") or "").strip()
        tier = str(row.get("tier") or "").strip().lower()
        if uid and tier in VALID_ROLE_TIERS:
            out[uid] = tier  # type: ignore[assignment]
    return out


async def list_admin_user_ids(*, conn: Any = None) -> list[str]:
    """Return all ``user_id`` rows with ``tier = 'admin'`` ordered by ``created_at``."""
    sql = (
        "SELECT user_id FROM dalton_user_roles "
        "WHERE tier = 'admin' ORDER BY created_at ASC, user_id ASC"
    )
    if conn is not None:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql)
            rows = await cur.fetchall()
    else:
        async with get_db_connection() as db_conn:
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(sql)
                rows = await cur.fetchall()
    return [str(r["user_id"]).strip() for r in rows if r and r.get("user_id")]


async def set_user_role(
    user_id: str,
    tier: RoleTier,
    *,
    granted_by: str | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Insert or update a user's role in ``dalton_user_roles``.

    Enforces last-admin protection: if ``user_id`` is currently the sole ``admin``
    and ``tier != 'admin'``, raises :class:`LastAdminProtectedError` (HTTP 409).
    """
    uid = str(user_id or "").strip()
    norm_tier = str(tier or "").strip().lower()
    if not uid:
        raise ValueError("user_id is required")
    if norm_tier not in VALID_ROLE_TIERS:
        raise ValueError(f"Invalid role tier: {tier!r}")

    async def _run(db_conn: Any) -> dict[str, Any]:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            previous_tier: RoleTier | None = None
            if norm_tier != "admin":
                # Lock all current admin rows and target row in deterministic C-collation
                # ascending order to remain deadlock-free with monitor FOR SHARE locks.
                await cur.execute(
                    "SELECT user_id, tier FROM dalton_user_roles "
                    'WHERE tier = \'admin\' OR user_id = %s ORDER BY user_id COLLATE "C" ASC FOR UPDATE',
                    (uid,),
                )
                admin_rows = await cur.fetchall()
                admin_ids = {
                    str(r["user_id"]).strip()
                    for r in admin_rows
                    if str(r.get("tier") or "").strip().lower() == "admin"
                }
                for r in admin_rows:
                    if str(r.get("user_id") or "").strip() == uid:
                        raw_prev = str(r.get("tier") or "").strip().lower()
                        if raw_prev in VALID_ROLE_TIERS:
                            previous_tier = raw_prev  # type: ignore[assignment]
                        break
                if uid in admin_ids and len(admin_ids) <= 1:
                    raise LastAdminProtectedError()
                await cur.execute(
                    "SELECT holder_user_id FROM dalton_credential_holder "
                    "WHERE singleton_id = 1 FOR SHARE"
                )
                holder_row = await cur.fetchone()
                if holder_row and str(holder_row.get("holder_user_id") or "").strip() == uid:
                    raise CredentialHolderProtectedError()
            else:
                await cur.execute(
                    "SELECT tier FROM dalton_user_roles WHERE user_id = %s FOR UPDATE",
                    (uid,),
                )
                prev_row = await cur.fetchone()
                if isinstance(prev_row, Mapping):
                    raw_prev = str(prev_row.get("tier") or "").strip().lower()
                    if raw_prev in VALID_ROLE_TIERS:
                        previous_tier = raw_prev  # type: ignore[assignment]

            await cur.execute(
                """
                INSERT INTO dalton_user_roles (user_id, tier, granted_by, created_at, updated_at)
                VALUES (%s, %s, %s, NOW(), NOW())
                ON CONFLICT (user_id) DO UPDATE
                SET tier = EXCLUDED.tier,
                    granted_by = EXCLUDED.granted_by,
                    updated_at = NOW()
                RETURNING user_id, tier, granted_by, created_at, updated_at
                """,
                (uid, norm_tier, granted_by),
            )
            row = await cur.fetchone()
            result_row = (
                dict(row)
                if row
                else {"user_id": uid, "tier": norm_tier, "granted_by": granted_by}
            )
            result_row["previous_tier"] = previous_tier
            return result_row

    if conn is not None:
        result = await _run(conn)
        await _notify_roles_changed(uid, publish=False)
    else:
        async with get_db_connection() as db_conn:
            async with db_conn.transaction():
                result = await _run(db_conn)
        await _notify_roles_changed(uid, publish=True)
    return result


async def delete_user_role(user_id: str, *, conn: Any = None) -> bool:
    """Delete a user's row from ``dalton_user_roles``.

    Enforces last-admin protection: if ``user_id`` is currently the sole ``admin``,
    raises :class:`LastAdminProtectedError` (HTTP 409). Returns True if a row was deleted.
    """
    uid = str(user_id or "").strip()
    if not uid:
        return False

    async def _run(db_conn: Any) -> bool:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT user_id, tier FROM dalton_user_roles "
                'WHERE tier = \'admin\' OR user_id = %s ORDER BY user_id COLLATE "C" ASC FOR UPDATE',
                (uid,),
            )
            admin_rows = await cur.fetchall()
            admin_ids = {
                str(r["user_id"]).strip()
                for r in admin_rows
                if str(r.get("tier") or "").strip().lower() == "admin"
            }
            if uid in admin_ids and len(admin_ids) <= 1:
                raise LastAdminProtectedError()
            await cur.execute(
                "SELECT holder_user_id FROM dalton_credential_holder "
                "WHERE singleton_id = 1 FOR SHARE"
            )
            holder_row = await cur.fetchone()
            if holder_row and str(holder_row.get("holder_user_id") or "").strip() == uid:
                raise CredentialHolderProtectedError()

            await cur.execute(
                "DELETE FROM dalton_user_roles WHERE user_id = %s RETURNING user_id",
                (uid,),
            )
            deleted = await cur.fetchone()
            if deleted is not None:
                from src.dalton.database.weixin_multi_account import (
                    revoke_weixin_account_on_member_removed_in_tx,
                )

                await revoke_weixin_account_on_member_removed_in_tx(
                    cur,
                    user_id=uid,
                    operator_user_id="system:roster-reconciler",
                )
            return deleted is not None

    if conn is not None:
        removed = await _run(conn)
        if removed:
            await _notify_roles_changed(uid, publish=False)
    else:
        async with get_db_connection() as db_conn:
            async with db_conn.transaction():
                removed = await _run(db_conn)
        if removed:
            await _notify_roles_changed(uid, publish=True)
    return removed


async def get_credential_holder_id(*, conn: Any = None) -> str | None:
    """Return the singleton ``holder_user_id`` from ``dalton_credential_holder``."""
    sql = "SELECT holder_user_id FROM dalton_credential_holder WHERE singleton_id = 1"
    if conn is not None:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql)
            row = await cur.fetchone()
    else:
        async with get_db_connection() as db_conn:
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(sql)
                row = await cur.fetchone()
    if not isinstance(row, Mapping):
        return None
    raw_holder = row.get("holder_user_id")
    if not isinstance(raw_holder, str):
        return None
    return raw_holder.strip() or None


async def set_credential_holder_id(
    holder_user_id: str,
    *,
    updated_by: str | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Upsert the singleton team credential holder in ``dalton_credential_holder``."""
    uid = str(holder_user_id or "").strip()
    if not uid:
        raise ValueError("holder_user_id is required")

    async def _run(db_conn: Any) -> dict[str, Any]:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                INSERT INTO dalton_credential_holder (singleton_id, holder_user_id, updated_by, updated_at)
                VALUES (1, %s, %s, NOW())
                ON CONFLICT (singleton_id) DO UPDATE
                SET holder_user_id = EXCLUDED.holder_user_id,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = NOW()
                RETURNING singleton_id, holder_user_id, updated_by, updated_at
                """,
                (uid, updated_by),
            )
            row = await cur.fetchone()
            return dict(row) if row else {"singleton_id": 1, "holder_user_id": uid, "updated_by": updated_by}

    if conn is not None:
        result = await _run(conn)
        await _notify_roles_changed(None, publish=False)
    else:
        async with get_db_connection() as db_conn:
            async with db_conn.transaction():
                result = await _run(db_conn)
        await _notify_roles_changed(None, publish=True)
    return result


async def record_role_audit(
    *,
    target_user_id: str,
    actor_user_id: str,
    action: str,
    previous_tier: str | None,
    new_tier: str | None,
    client_ip: str | None = None,
    conn: Any,
) -> None:
    """Append an immutable audit entry to ``dalton_user_role_audit`` inside ``conn``."""
    norm_action = str(action or "").strip()
    if norm_action not in VALID_ROLE_AUDIT_ACTIONS:
        raise ValueError(f"Invalid role audit action: {action!r}")
    target_uid = str(target_user_id or "").strip()
    actor_uid = str(actor_user_id or "").strip() or "system"
    if not target_uid:
        return
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            INSERT INTO dalton_user_role_audit (
                target_user_id, actor_user_id, action,
                previous_tier, new_tier, client_ip, created_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, NOW())
            """,
            (target_uid, actor_uid, norm_action, previous_tier, new_tier, client_ip),
        )


async def count_active_admins(*, conn: Any = None) -> int:
    """Return the count of ``tier = 'admin'`` rows in ``dalton_user_roles``."""
    sql = "SELECT COUNT(*) AS cnt FROM dalton_user_roles WHERE tier = 'admin'"
    if conn is not None:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql)
            row = await cur.fetchone()
    else:
        async with get_db_connection() as db_conn:
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(sql)
                row = await cur.fetchone()
    if not isinstance(row, Mapping):
        return 0
    val = row.get("cnt", row.get("count", 0))
    return int(val or 0)


async def get_roster_import_state(*, conn: Any = None) -> dict[str, Any] | None:
    """Return the singleton ``dalton_roster_import_state`` row, or ``None`` if absent."""
    sql = (
        "SELECT singleton_id, roles_sealed, holder_sealed, imported_at "
        "FROM dalton_roster_import_state WHERE singleton_id = 1"
    )
    if conn is not None:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql)
            row = await cur.fetchone()
    else:
        async with get_db_connection() as db_conn:
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(sql)
                row = await cur.fetchone()
    if not isinstance(row, Mapping):
        return None
    return {
        "singleton_id": 1,
        "roles_sealed": bool(row.get("roles_sealed")),
        "holder_sealed": bool(row.get("holder_sealed")),
        "imported_at": row.get("imported_at"),
    }


async def record_pending_invite_role(
    *,
    user_id: str,
    tier: RoleTier,
    granted_by: str,
    conn: Any,
) -> RoleTier | None:
    """Record ``user_id -> tier`` in ``dalton_pending_roles_by_uuid`` on invite redemption.

    Does NOT pre-create a ``users`` row so first ``/auth/sync`` still enters
    ``create_user_from_auth`` with real timezone, ``auth_provider``, and default preferences.
    Admin invites are granted exclusively through this UUID-bound path.
    """
    uid = str(user_id or "").strip()
    norm_tier = str(tier or "").strip().lower()
    if not uid or norm_tier not in VALID_ROLE_TIERS:
        return None
    actor = str(granted_by or "").strip() or "invite"
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            INSERT INTO dalton_pending_roles_by_uuid (
                user_id, tier, source, granted_by, created_at, updated_at
            )
            VALUES (%s, %s, 'invite_redeem', %s, NOW(), NOW())
            ON CONFLICT (user_id) DO UPDATE
            SET tier = EXCLUDED.tier,
                source = 'invite_redeem',
                granted_by = EXCLUDED.granted_by,
                updated_at = NOW()
            WHERE dalton_pending_roles_by_uuid.source <> 'pending_pm'
            """,
            (uid, norm_tier, actor),
        )
    return norm_tier  # type: ignore[return-value]


_TIER_RANK: dict[str, int] = {"external": 1, "internal": 2, "admin": 3}


async def get_roster_pending_tier(
    email: str,
    *,
    conn: Any = None,
) -> Literal["internal", "external"] | None:
    """Return ``dalton_roster_pending.initial_tier`` for ``email`` via ``LOWER(BTRIM(...))``.

    Strictly returns ``'internal'``, ``'external'``, or ``None`` — never ``'admin'``.
    """
    normalized = str(email or "").strip().lower()
    if not normalized:
        return None
    sql = """
        SELECT initial_tier
        FROM dalton_roster_pending
        WHERE LOWER(BTRIM(email_norm)) = LOWER(BTRIM(%s))
        LIMIT 1
    """
    if conn is not None:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (normalized,))
            row = await cur.fetchone()
    else:
        async with get_db_connection() as db_conn:
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(sql, (normalized,))
                row = await cur.fetchone()
    if not isinstance(row, Mapping):
        return None
    raw = row.get("initial_tier")
    if not isinstance(raw, str):
        return None
    tier = raw.strip().lower()
    if tier in VALID_INITIAL_MEMBER_TIERS:
        return tier  # type: ignore[return-value]
    return None


async def sync_roster_pending_emails(
    allowed_emails: Iterable[str],
    *,
    conn: Any,
) -> int:
    """Idempotently sync ``DALTON_ALLOWED_EMAILS`` into dedicated ``dalton_roster_pending``.

    Never writes to ``dalton_members`` (preserving rollback safety for legacy admission).
    Handles empty allowlists cleanly without untyped ``ANY(%s)`` parameters, and normalizes
    keys by updating existing rows matched on ``LOWER(BTRIM(email_norm))`` before inserting
    missing entries.
    """
    normalized_list = sorted(
        {str(e or "").strip().lower() for e in allowed_emails if str(e or "").strip()}
    )
    async with conn.cursor(row_factory=dict_row) as cur:
        if normalized_list:
            await cur.execute(
                """
                DELETE FROM dalton_roster_pending
                WHERE NOT (LOWER(BTRIM(email_norm)) = ANY(%s::text[]))
                """,
                (normalized_list,),
            )
        else:
            await cur.execute("DELETE FROM dalton_roster_pending")
        for email_norm in normalized_list:
            await cur.execute(
                """
                DELETE FROM dalton_roster_pending
                WHERE LOWER(BTRIM(email_norm)) = LOWER(BTRIM(%s))
                  AND email_norm <> %s
                  AND EXISTS (
                      SELECT 1 FROM dalton_roster_pending WHERE email_norm = %s
                  )
                """,
                (email_norm, email_norm, email_norm),
            )
            await cur.execute(
                """
                UPDATE dalton_roster_pending
                SET email_norm = %s,
                    initial_tier = 'internal',
                    updated_at = NOW()
                WHERE LOWER(BTRIM(email_norm)) = LOWER(BTRIM(%s))
                RETURNING email_norm
                """,
                (email_norm, email_norm),
            )
            updated = await cur.fetchone()
            if not isinstance(updated, Mapping):
                await cur.execute(
                    """
                    INSERT INTO dalton_roster_pending (email_norm, initial_tier, updated_at)
                    VALUES (%s, 'internal', NOW())
                    ON CONFLICT (email_norm) DO UPDATE
                    SET initial_tier = 'internal',
                        updated_at = NOW()
                    """,
                    (email_norm,),
                )
    return len(normalized_list)


async def seed_user_role_on_first_login(
    user_id: str,
    email: str | None = None,
    *,
    conn: Any = None,
    seal_holder: bool = False,
) -> RoleTier | None:
    """Idempotently seed a missing ``dalton_user_roles`` row on first login / auth sync.

    Uses row-level ``ON CONFLICT DO NOTHING`` without acquiring any global advisory lock
    or locking ``dalton_roster_import_state``. Consults only dedicated pending tables and
    existing ``dalton_members`` (never reads ``dalton_invites`` by email and never grants
    ``'admin'`` by email):

    1. Reads ``dalton_pending_roles_by_uuid`` by exact UUID and ``dalton_roster_pending``
       by ``LOWER(BTRIM(email))``; allows allowlist ``'internal'`` to take precedence over
       an ``'external'`` invite pending entry (matching today's allowlist > invite rule).
    2. Otherwise falls back to read-only ``dalton_members`` (``LOWER(BTRIM(email))``) -> ``'external'``.
    3. While unsealed (``roles_sealed = FALSE``), always writes ``granted_by = 'member_seed'``
       so startup recomputation can cleanly reconcile env/allowlist changes.
    4. Otherwise, no role row is written.
    """
    from src.dalton.company_identity import is_company_system_user
    from src.dalton.settings import get_configured_pm_user_ids

    uid = str(user_id or "").strip()
    if not uid or is_company_system_user(uid):
        return None
    norm_email = str(email or "").strip().lower()

    async def _run(db_conn: Any) -> RoleTier | None:
        existing_tier = await get_user_role(uid, conn=db_conn)
        if existing_tier is not None:
            return existing_tier

        # 1. Exact UUID match in dalton_pending_roles_by_uuid (point lookup, no global lock)
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT tier, source, granted_by
                FROM dalton_pending_roles_by_uuid
                WHERE user_id = %s
                """,
                (uid,),
            )
            pending_uuid_row = await cur.fetchone()

        pending_tier = ""
        pending_source = ""
        pending_grantor = ""
        if isinstance(pending_uuid_row, Mapping):
            raw_tier = pending_uuid_row.get("tier")
            raw_source = pending_uuid_row.get("source")
            raw_grantor = pending_uuid_row.get("granted_by")
            t = raw_tier.strip().lower() if isinstance(raw_tier, str) else ""
            s = raw_source.strip().lower() if isinstance(raw_source, str) else ""
            if t in VALID_ROLE_TIERS and s in ("pending_pm", "invite_redeem"):
                pending_tier = t
                pending_source = s
                pending_grantor = raw_grantor.strip() if isinstance(raw_grantor, str) else ""

        # 2. Normalized email match in dedicated dalton_roster_pending (strictly internal/external)
        pending_email_tier: Literal["internal", "external"] | None = None
        if norm_email:
            pending_email_tier = await get_roster_pending_tier(norm_email, conn=db_conn)

        # Resolve effective tier: allowlist ('internal') beats an 'external' invite pending row;
        # UUID-bound 'admin' always stays 'admin'.
        chosen_tier: RoleTier | None = None
        from_pending_uuid = False
        if pending_tier and pending_email_tier:
            if _TIER_RANK[pending_email_tier] > _TIER_RANK[pending_tier]:
                chosen_tier = pending_email_tier
            else:
                chosen_tier = pending_tier  # type: ignore[assignment]
                from_pending_uuid = True
        elif pending_tier:
            chosen_tier = pending_tier  # type: ignore[assignment]
            from_pending_uuid = True
        elif pending_email_tier in VALID_INITIAL_MEMBER_TIERS:
            chosen_tier = pending_email_tier
        elif norm_email:
            # 3. Read-only fallback to existing dalton_members (invited members -> external)
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT email
                    FROM dalton_members
                    WHERE LOWER(BTRIM(email)) = LOWER(BTRIM(%s))
                    LIMIT 1
                    """,
                    (norm_email,),
                )
                member_row = await cur.fetchone()
            if isinstance(member_row, Mapping) and isinstance(member_row.get("email"), str):
                chosen_tier = "external"

        if chosen_tier not in VALID_ROLE_TIERS:
            return None

        # Check sealing state with plain read (NO FOR UPDATE, NO advisory lock)
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT roles_sealed, holder_sealed FROM dalton_roster_import_state "
                "WHERE singleton_id = 1"
            )
            st = await cur.fetchone()
        roles_sealed = bool(st.get("roles_sealed")) if isinstance(st, Mapping) else False
        holder_sealed = bool(st.get("holder_sealed")) if isinstance(st, Mapping) else False

        # While unsealed (Step 1), ALL first-login role writes use granted_by='member_seed'
        # so startup recomputation reconciles subsequent allowlist / roster changes.
        if roles_sealed and from_pending_uuid and pending_source == "invite_redeem":
            role_granted_by = "invite_redeem"
            audit_action = "invite_redeem"
            audit_actor = pending_grantor or "invite"
        else:
            role_granted_by = "member_seed"
            audit_action = "member_seed"
            audit_actor = "system:first_login"

        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                INSERT INTO dalton_user_roles (
                    user_id, tier, granted_by, created_at, updated_at
                )
                VALUES (%s, %s, %s, NOW(), NOW())
                ON CONFLICT (user_id) DO NOTHING
                RETURNING tier
                """,
                (uid, chosen_tier, role_granted_by),
            )
            inserted = await cur.fetchone()
            if pending_tier:
                await cur.execute(
                    "DELETE FROM dalton_pending_roles_by_uuid WHERE user_id = %s",
                    (uid,),
                )
            if isinstance(inserted, Mapping) and inserted.get("tier") in VALID_ROLE_TIERS:
                await record_role_audit(
                    target_user_id=uid,
                    actor_user_id=audit_actor,
                    action=audit_action,
                    previous_tier=None,
                    new_tier=chosen_tier,
                    conn=db_conn,
                )
            if pending_source == "pending_pm" and chosen_tier == "admin" and not holder_sealed:
                pm_ids = get_configured_pm_user_ids()
                if pm_ids and pm_ids[0] == uid:
                    await cur.execute(
                        """
                        INSERT INTO dalton_credential_holder (
                            singleton_id, holder_user_id, updated_by, updated_at
                        )
                        VALUES (1, %s, 'member_seed', NOW())
                        ON CONFLICT (singleton_id) DO UPDATE
                        SET holder_user_id = EXCLUDED.holder_user_id,
                            updated_by = EXCLUDED.updated_by,
                            updated_at = NOW()
                        """,
                        (uid,),
                    )
                    if seal_holder or roles_sealed:
                        await cur.execute(
                            """
                            UPDATE dalton_roster_import_state
                            SET holder_sealed = TRUE
                            WHERE singleton_id = 1
                            """
                        )
        return chosen_tier

    if conn is not None:
        seeded = await _run(conn)
        if seeded is not None:
            await _notify_roles_changed(uid, publish=False)
        return seeded
    async with get_db_connection() as db_conn:
        async with db_conn.transaction():
            seeded = await _run(db_conn)
    if seeded is not None:
        await _notify_roles_changed(uid, publish=True)
    return seeded


async def maybe_seed_user_role_on_login(
    *,
    user_id: str,
    email: str | None = None,
    conn: Any = None,
    seal_holder: bool = False,
) -> RoleTier | None:
    """Best-effort first-login / auth-sync role seeding for Supabase auth mode.

    No-ops outside ``DALTON_AUTH_MODE=supabase`` and never disrupts login if
    ``d073`` tables are absent or the DB pool is unavailable.
    """
    from src.dalton.settings import is_dalton_supabase_auth_enabled

    if not is_dalton_supabase_auth_enabled():
        return None
    try:
        if conn is not None:
            async with conn.transaction():
                return await seed_user_role_on_first_login(
                    user_id=user_id,
                    email=email,
                    conn=conn,
                    seal_holder=seal_holder,
                )
        return await seed_user_role_on_first_login(
            user_id=user_id,
            email=email,
            conn=None,
            seal_holder=seal_holder,
        )
    except Exception as exc:
        logger.warning(
            "First-login role seed skipped for user_id=%s (%s)",
            str(user_id or "").strip()[:8],
            type(exc).__name__,
        )
        return None
