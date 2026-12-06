"""Raw psycopg3 SQL queries for Dalton team members (`dalton_members`) and invites (`dalton_invites`)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Mapping

from psycopg.rows import dict_row

from src.server.database.pool import get_db_connection
from src.server.database.sql_fences import advisory_key


def _normalize_row(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    if out.get("invite_id") is not None:
        out["invite_id"] = str(out["invite_id"])
    return out


def _iso_or_none(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _format_member_role_row(row: Mapping[str, Any]) -> dict[str, Any]:
    uid = str(row.get("user_id") or "").strip()
    raw_name = row.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
    raw_email = row.get("email")
    email = raw_email.strip() if isinstance(raw_email, str) and raw_email.strip() else None
    raw_tier = str(row.get("tier") or "external").strip().lower()
    tier = raw_tier if raw_tier in ("admin", "internal", "external") else "external"
    raw_granted_by = row.get("granted_by")
    granted_by = (
        raw_granted_by.strip()
        if isinstance(raw_granted_by, str) and raw_granted_by.strip()
        else None
    )
    return {
        "user_id": uid,
        "name": name,
        "email": email,
        "display_name": name or email or uid,
        "tier": tier,
        "granted_by": granted_by,
        "updated_at": _iso_or_none(row.get("updated_at")),
        "is_credential_holder": bool(row.get("is_credential_holder")),
    }


async def list_members_with_roles(*, conn: Any = None) -> list[dict[str, Any]]:
    """Return all team members in ``dalton_user_roles`` joined with ``users`` and credential holder status."""
    from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID

    sql = """
        SELECT
            r.user_id,
            u.name,
            u.email,
            r.tier,
            r.granted_by,
            r.updated_at,
            (h.holder_user_id IS NOT NULL AND h.holder_user_id = r.user_id) AS is_credential_holder
        FROM dalton_user_roles r
        JOIN users u ON u.user_id = r.user_id
        LEFT JOIN dalton_credential_holder h ON h.singleton_id = 1
        WHERE r.user_id <> %s
        ORDER BY
            CASE r.tier
                WHEN 'admin' THEN 0
                WHEN 'internal' THEN 1
                ELSE 2
            END ASC,
            LOWER(COALESCE(NULLIF(BTRIM(u.name), ''), NULLIF(BTRIM(u.email), ''), r.user_id)) ASC,
            r.user_id ASC
    """
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (COMPANY_SYSTEM_USER_ID,))
            rows = await cur.fetchall()
            return [_format_member_role_row(r) for r in rows if isinstance(r, Mapping)]


async def get_member_with_role(
    user_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Return one member row from ``dalton_user_roles`` joined with ``users`` and holder status."""
    uid = str(user_id or "").strip()
    if not uid:
        return None
    sql = """
        SELECT
            r.user_id,
            u.name,
            u.email,
            r.tier,
            r.granted_by,
            r.updated_at,
            (h.holder_user_id IS NOT NULL AND h.holder_user_id = r.user_id) AS is_credential_holder
        FROM dalton_user_roles r
        JOIN users u ON u.user_id = r.user_id
        LEFT JOIN dalton_credential_holder h ON h.singleton_id = 1
        WHERE r.user_id = %s
        LIMIT 1
    """
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (uid,))
            row = await cur.fetchone()
            return _format_member_role_row(row) if isinstance(row, Mapping) else None


async def disable_user_cos_sharing(
    user_id: str,
    *,
    conn: Any,
) -> None:
    """Set ``dalton_user_sharing.cos_rw_enabled = FALSE`` inside an existing transaction."""
    uid = str(user_id or "").strip()
    if not uid:
        return
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            INSERT INTO dalton_user_sharing (user_id, cos_rw_enabled, updated_at)
            VALUES (%s, FALSE, NOW())
            ON CONFLICT (user_id) DO UPDATE
            SET cos_rw_enabled = FALSE,
                updated_at = NOW()
            """,
            (uid,),
        )


async def list_member_emails(*, conn: Any = None) -> set[str]:
    """Return all lowercase member emails stored in ``dalton_members``."""
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT email FROM dalton_members")
            rows = await cur.fetchall()
            return {
                str(r["email"]).strip().lower()
                for r in rows
                if r and r.get("email") and str(r["email"]).strip()
            }


async def list_local_role_member_emails(*, conn: Any = None) -> set[str]:
    """Return lowercase emails for all users holding a role row in ``dalton_user_roles``."""
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT LOWER(BTRIM(u.email)) AS email
                FROM dalton_user_roles r
                JOIN users u ON u.user_id = r.user_id
                WHERE u.email IS NOT NULL AND BTRIM(u.email) <> ''
                """
            )
            rows = await cur.fetchall()
            return {
                str(r["email"]).strip().lower()
                for r in rows
                if r and r.get("email") and str(r["email"]).strip()
            }


async def list_roster_pending_emails(*, conn: Any = None) -> set[str]:
    """Return lowercase emails staged in ``dalton_roster_pending`` awaiting first login."""
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT LOWER(BTRIM(email_norm)) AS email
                FROM dalton_roster_pending
                WHERE email_norm IS NOT NULL AND BTRIM(email_norm) <> ''
                """
            )
            rows = await cur.fetchall()
            return {
                str(r["email"]).strip().lower()
                for r in rows
                if r and r.get("email") and str(r["email"]).strip()
            }


async def has_pending_role_by_uuid(user_id: str, *, conn: Any = None) -> bool:
    """Return True when ``user_id`` has a CLI-staged row in ``dalton_pending_roles_by_uuid``."""
    uid = str(user_id or "").strip()
    if not uid:
        return False
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT 1
                FROM dalton_pending_roles_by_uuid
                WHERE user_id = %s
                  AND granted_by = 'cli'
                LIMIT 1
                """,
                (uid,),
            )
            return await cur.fetchone() is not None


async def get_member_by_email(
    email: str,
    *,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Return the ``dalton_members`` row for ``email`` via ``LOWER(BTRIM(...))``."""
    normalized = str(email or "").strip().lower()
    if not normalized:
        return None
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT email, username, source, invited_by_user_id, created_at
                FROM dalton_members
                WHERE LOWER(BTRIM(email)) = LOWER(BTRIM(%s))
                LIMIT 1
                """,
                (normalized,),
            )
            row = await cur.fetchone()
            return _normalize_row(row)


async def get_member_by_username(
    username: str,
    *,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Return the ``dalton_members`` row for ``username`` (lowercase)."""
    normalized = str(username or "").strip().lower()
    if not normalized:
        return None
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT email, username, source, invited_by_user_id, created_at
                FROM dalton_members
                WHERE username = %s
                """,
                (normalized,),
            )
            row = await cur.fetchone()
            return _normalize_row(row)


async def insert_member(
    *,
    email: str,
    username: str | None,
    source: str,
    invited_by_user_id: str | None,
    conn: Any = None,
) -> dict[str, Any]:
    """Insert a new row into ``dalton_members``."""
    normalized_email = str(email or "").strip().lower()
    normalized_username = str(username).strip().lower() if username is not None else None
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                INSERT INTO dalton_members (email, username, source, invited_by_user_id)
                VALUES (%s, %s, %s, %s)
                RETURNING email, username, source, invited_by_user_id, created_at
                """,
                (normalized_email, normalized_username, source, invited_by_user_id),
            )
            row = await cur.fetchone()
            return _normalize_row(row) or {
                "email": normalized_email,
                "username": normalized_username,
                "source": source,
                "invited_by_user_id": invited_by_user_id,
            }


async def insert_invite(
    *,
    invite_id: str | None = None,
    token_sha256: str,
    created_by_user_id: str,
    expires_at: datetime,
    tier: str | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Insert a new single-use invite into ``dalton_invites`` (storing only ``token_sha256``)."""
    resolved_id = str(uuid.UUID(invite_id)) if invite_id else str(uuid.uuid4())
    norm_tier = str(tier).strip().lower() if tier is not None else None
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            if norm_tier is not None:
                await cur.execute(
                    """
                    INSERT INTO dalton_invites (
                        invite_id, token_sha256, created_by_user_id, expires_at, tier
                    )
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING
                        invite_id::text AS invite_id,
                        token_sha256,
                        created_by_user_id,
                        created_at,
                        expires_at,
                        tier,
                        redeeming_username,
                        redeeming_at,
                        used_at,
                        used_by_email,
                        supabase_user_id,
                        revoked_at
                    """,
                    (resolved_id, token_sha256, created_by_user_id, expires_at, norm_tier),
                )
            else:
                await cur.execute(
                    """
                    INSERT INTO dalton_invites (
                        invite_id, token_sha256, created_by_user_id, expires_at
                    )
                    VALUES (%s, %s, %s, %s)
                    RETURNING
                        invite_id::text AS invite_id,
                        token_sha256,
                        created_by_user_id,
                        created_at,
                        expires_at,
                        redeeming_username,
                        redeeming_at,
                        used_at,
                        used_by_email,
                        supabase_user_id,
                        revoked_at
                    """,
                    (resolved_id, token_sha256, created_by_user_id, expires_at),
                )
            row = await cur.fetchone()
            return _normalize_row(row) or {
                "invite_id": resolved_id,
                "token_sha256": token_sha256,
                "created_by_user_id": created_by_user_id,
                "expires_at": expires_at,
                "tier": norm_tier or "external",
                "redeeming_username": None,
                "redeeming_at": None,
                "used_at": None,
                "used_by_email": None,
                "supabase_user_id": None,
                "revoked_at": None,
            }


async def lock_invite_creator(
    created_by_user_id: str,
    *,
    conn: Any,
) -> int:
    """Acquire a transaction-scoped advisory lock for ``created_by_user_id`` invite quota checks."""
    uid = str(created_by_user_id or "").strip()
    lock_key = advisory_key("dalton_invites", uid)
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT pg_advisory_xact_lock(%s)",
            (lock_key,),
        )
    return lock_key


async def count_active_invites_by_creator(
    created_by_user_id: str,
    *,
    conn: Any = None,
) -> int:
    """Count active (unused, unrevoked, unexpired) invites created by ``created_by_user_id``."""
    uid = str(created_by_user_id or "").strip()
    if not uid:
        return 0
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT COUNT(*) AS active_count
                FROM dalton_invites
                WHERE created_by_user_id = %s
                  AND used_at IS NULL
                  AND revoked_at IS NULL
                  AND expires_at > NOW()
                """,
                (uid,),
            )
            row = await cur.fetchone()
            if not row:
                return 0
            return int(row.get("active_count", row.get("count", 0)) or 0)


async def list_invites(
    *,
    created_by_user_id: str | None = None,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """List invites ordered by ``created_at DESC`` without exposing ``token_sha256``.

    When ``created_by_user_id`` is provided, filters in SQL by owner; otherwise returns all rows.
    """
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            if created_by_user_id is not None:
                uid = str(created_by_user_id).strip()
                await cur.execute(
                    """
                    SELECT
                        i.invite_id::text AS invite_id,
                        i.created_by_user_id,
                        i.created_at,
                        i.expires_at,
                        i.tier,
                        i.redeeming_username,
                        i.redeeming_at,
                        i.used_at,
                        i.used_by_email,
                        i.supabase_user_id,
                        i.revoked_at,
                        m.username AS used_by_username
                    FROM dalton_invites i
                    LEFT JOIN dalton_members m ON m.email = i.used_by_email
                    WHERE i.created_by_user_id = %s
                    ORDER BY i.created_at DESC
                    """,
                    (uid,),
                )
            else:
                await cur.execute(
                    """
                    SELECT
                        i.invite_id::text AS invite_id,
                        i.created_by_user_id,
                        i.created_at,
                        i.expires_at,
                        i.tier,
                        i.redeeming_username,
                        i.redeeming_at,
                        i.used_at,
                        i.used_by_email,
                        i.supabase_user_id,
                        i.revoked_at,
                        m.username AS used_by_username
                    FROM dalton_invites i
                    LEFT JOIN dalton_members m ON m.email = i.used_by_email
                    ORDER BY i.created_at DESC
                    """
                )
            rows = await cur.fetchall()
            return [_normalize_row(r) for r in rows if r is not None]  # type: ignore[misc]


async def get_invite_by_id(
    invite_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Fetch an invite by UUID without exposing ``token_sha256``."""
    try:
        normalized_id = str(uuid.UUID(str(invite_id).strip()))
    except (ValueError, TypeError):
        return None
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT
                    invite_id::text AS invite_id,
                    created_by_user_id,
                    created_at,
                    expires_at,
                    tier,
                    redeeming_username,
                    redeeming_at,
                    used_at,
                    used_by_email,
                    supabase_user_id,
                    revoked_at
                FROM dalton_invites
                WHERE invite_id = %s
                """,
                (normalized_id,),
            )
            row = await cur.fetchone()
            return _normalize_row(row)


async def revoke_invite(
    invite_id: str,
    *,
    created_by_user_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Mark an unused invite as revoked (`revoked_at = COALESCE(revoked_at, NOW())`).

    When ``created_by_user_id`` is provided, restricts the UPDATE to rows owned by that user.
    """
    try:
        normalized_id = str(uuid.UUID(str(invite_id).strip()))
    except (ValueError, TypeError):
        return None
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            if created_by_user_id is not None:
                uid = str(created_by_user_id).strip()
                await cur.execute(
                    """
                    UPDATE dalton_invites
                    SET revoked_at = COALESCE(revoked_at, NOW())
                    WHERE invite_id = %s AND created_by_user_id = %s AND used_at IS NULL
                    RETURNING
                        invite_id::text AS invite_id,
                        created_by_user_id,
                        created_at,
                        expires_at,
                        tier,
                        redeeming_username,
                        redeeming_at,
                        used_at,
                        used_by_email,
                        supabase_user_id,
                        revoked_at
                    """,
                    (normalized_id, uid),
                )
            else:
                await cur.execute(
                    """
                    UPDATE dalton_invites
                    SET revoked_at = COALESCE(revoked_at, NOW())
                    WHERE invite_id = %s AND used_at IS NULL
                    RETURNING
                        invite_id::text AS invite_id,
                        created_by_user_id,
                        created_at,
                        expires_at,
                        tier,
                        redeeming_username,
                        redeeming_at,
                        used_at,
                        used_by_email,
                        supabase_user_id,
                        revoked_at
                    """,
                    (normalized_id,),
                )
            row = await cur.fetchone()
            return _normalize_row(row)


async def get_invite_by_token_hash(
    token_sha256: str,
    *,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Return the invite row matching ``token_sha256``."""
    digest = str(token_sha256 or "").strip().lower()
    if not digest:
        return None
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT
                    invite_id::text AS invite_id,
                    token_sha256,
                    created_by_user_id,
                    created_at,
                    expires_at,
                    tier,
                    redeeming_username,
                    redeeming_at,
                    used_at,
                    used_by_email,
                    supabase_user_id,
                    revoked_at
                FROM dalton_invites
                WHERE token_sha256 = %s
                """,
                (digest,),
            )
            row = await cur.fetchone()
            return _normalize_row(row)


async def lock_invite_by_token_hash(
    token_sha256: str,
    *,
    conn: Any,
) -> dict[str, Any] | None:
    """Lock and return the invite row matching ``token_sha256`` via ``SELECT ... FOR UPDATE``."""
    digest = str(token_sha256 or "").strip().lower()
    if not digest:
        return None
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT
                invite_id::text AS invite_id,
                token_sha256,
                created_by_user_id,
                created_at,
                expires_at,
                tier,
                redeeming_username,
                redeeming_at,
                used_at,
                used_by_email,
                supabase_user_id,
                revoked_at
            FROM dalton_invites
            WHERE token_sha256 = %s
            FOR UPDATE
            """,
            (digest,),
        )
        row = await cur.fetchone()
        return _normalize_row(row)


async def mark_invite_redeeming(
    *,
    invite_id: str,
    redeeming_username: str,
    conn: Any,
) -> dict[str, Any] | None:
    """Mark a locked invite row as in-progress redeeming (`redeeming_username`, `redeeming_at`)."""
    normalized_id = str(uuid.UUID(str(invite_id).strip()))
    normalized_username = str(redeeming_username or "").strip().lower()
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            UPDATE dalton_invites
            SET
                redeeming_username = %s,
                redeeming_at = COALESCE(redeeming_at, NOW())
            WHERE invite_id = %s
              AND used_at IS NULL
              AND revoked_at IS NULL
              AND (redeeming_username IS NULL OR redeeming_username = %s)
            RETURNING
                invite_id::text AS invite_id,
                token_sha256,
                created_by_user_id,
                created_at,
                expires_at,
                tier,
                redeeming_username,
                redeeming_at,
                used_at,
                used_by_email,
                supabase_user_id,
                revoked_at
            """,
            (normalized_username, normalized_id, normalized_username),
        )
        row = await cur.fetchone()
        return _normalize_row(row)


async def clear_invite_redeeming(
    *,
    invite_id: str,
    redeeming_username: str,
    conn: Any = None,
) -> None:
    """Reset `redeeming_username` and `redeeming_at` on an unused invite matching `redeeming_username`."""
    normalized_id = str(uuid.UUID(str(invite_id).strip()))
    normalized_username = str(redeeming_username or "").strip().lower()
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                UPDATE dalton_invites
                SET redeeming_username = NULL, redeeming_at = NULL
                WHERE invite_id = %s AND used_at IS NULL AND redeeming_username = %s
                """,
                (normalized_id, normalized_username),
            )


async def mark_invite_used(
    *,
    invite_id: str,
    used_by_email: str,
    supabase_user_id: str | None = None,
    conn: Any,
) -> dict[str, Any] | None:
    """Mark a locked invite row as used (`used_at = NOW()`, `used_by_email`, `supabase_user_id`)."""
    normalized_id = str(uuid.UUID(str(invite_id).strip()))
    normalized_email = str(used_by_email or "").strip().lower()
    normalized_sb_uid = str(supabase_user_id).strip() if supabase_user_id else None
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            UPDATE dalton_invites
            SET
                used_at = NOW(),
                used_by_email = %s,
                supabase_user_id = COALESCE(%s, supabase_user_id)
            WHERE invite_id = %s AND used_at IS NULL AND revoked_at IS NULL
            RETURNING
                invite_id::text AS invite_id,
                created_by_user_id,
                created_at,
                expires_at,
                tier,
                redeeming_username,
                redeeming_at,
                used_at,
                used_by_email,
                supabase_user_id,
                revoked_at
            """,
            (normalized_email, normalized_sb_uid, normalized_id),
        )
        row = await cur.fetchone()
        return _normalize_row(row)
