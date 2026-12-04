"""Background batch shadow audit comparing env-based tier rules against DB state (Step 1).

Runs completely outside the HTTP / MCP / LLM request path:
- Executes once on startup (after the DB pool opens and startup import finishes) and every
  30 minutes thereafter in ``DALTON_AUTH_MODE=supabase``.
- Uses an independent short-lived read-only PostgreSQL connection with ``statement_timeout``
  set explicitly, never borrowing from the business pool or joining any business transaction.
- Compares every ``users`` row (excluding ``system:dalton-company``) across four checks:
  1. ``user_tier`` (calling-user tier: env vs ``dalton_user_roles``)
  2. ``owner_tier`` (resource-owner tier: env vs ``users LEFT JOIN dalton_user_roles``)
  3. ``member_status`` (liveness / admission aligned with today's semantics: allowlist-outside
     PM evaluates to ``'removed'``)
  4. ``credential_holder`` & ``primary_admin`` (skipped when ``DALTON_PM_USER_IDS[0]`` has
     not yet landed in ``users``).
- Logs ``[TIER_SHADOW_MISMATCH]`` at WARNING (carrying only the first 8 chars of ``user_id``
  and both sides' values) on any discrepancy, plus one ``[TIER_SHADOW_SUMMARY]`` count log
  per round.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row

from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.settings import (
    get_configured_pm_user_ids,
    get_dalton_allowed_emails,
    is_dalton_supabase_auth_enabled,
)

logger = logging.getLogger(__name__)

TIER_SHADOW_AUDIT_INTERVAL_S: float = 1800.0  # 30 minutes
TIER_SHADOW_STATEMENT_TIMEOUT_MS: int = 10_000
TIER_SHADOW_CONNECT_TIMEOUT_S: int = 3
_VALID_TIERS: frozenset[str] = frozenset({"admin", "internal", "external"})


def is_tier_shadow_audit_enabled() -> bool:
    """Return True when the Step 1 background batch shadow audit should run."""
    return is_dalton_supabase_auth_enabled()


@asynccontextmanager
async def _open_readonly_shadow_connection(
    *,
    statement_timeout_ms: int = TIER_SHADOW_STATEMENT_TIMEOUT_MS,
) -> AsyncIterator[Any]:
    """Open an independent short-lived read-only connection with ``statement_timeout``."""
    from src.server.database.pool import get_db_connection_string

    timeout_ms = max(500, int(statement_timeout_ms))
    conn = await psycopg.AsyncConnection.connect(
        get_db_connection_string(),
        connect_timeout=TIER_SHADOW_CONNECT_TIMEOUT_S,
        autocommit=True,
    )
    try:
        conn.prepare_threshold = None
        async with conn.cursor() as cur:
            await cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            await cur.execute(f"SET statement_timeout = {timeout_ms}")
        yield conn
    finally:
        await conn.close()


async def run_tier_shadow_audit_once(
    *,
    conn_factory: Callable[[], AbstractAsyncContextManager[Any]] | None = None,
    statement_timeout_ms: int = TIER_SHADOW_STATEMENT_TIMEOUT_MS,
    target_logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Execute one full read-only batch shadow comparison pass and emit summary logs."""
    log = target_logger or logger
    pm_ids = list(
        dict.fromkeys(u.strip() for u in get_configured_pm_user_ids() if str(u or "").strip())
    )
    pm_id_set = set(pm_ids)
    allowed_emails = get_dalton_allowed_emails()

    factory = (
        conn_factory
        if conn_factory is not None
        else (lambda: _open_readonly_shadow_connection(statement_timeout_ms=statement_timeout_ms))
    )

    async with factory() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT user_id, LOWER(BTRIM(COALESCE(email, ''))) AS norm_email
                FROM users
                WHERE user_id <> %s
                ORDER BY user_id ASC
                """,
                (COMPANY_SYSTEM_USER_ID,),
            )
            user_rows = await cur.fetchall() or []

            await cur.execute(
                """
                SELECT user_id, tier
                FROM dalton_user_roles
                ORDER BY created_at ASC, user_id ASC
                """
            )
            role_rows = await cur.fetchall() or []

            await cur.execute(
                """
                SELECT LOWER(BTRIM(email)) AS email
                FROM dalton_members
                WHERE email IS NOT NULL AND BTRIM(email) <> ''
                """
            )
            member_rows = await cur.fetchall() or []

            await cur.execute(
                """
                SELECT LOWER(BTRIM(email_norm)) AS email_norm
                FROM dalton_roster_pending
                WHERE email_norm IS NOT NULL AND BTRIM(email_norm) <> ''
                """
            )
            pending_rows = await cur.fetchall() or []

            await cur.execute(
                """
                SELECT holder_user_id
                FROM dalton_credential_holder
                WHERE singleton_id = 1
                """
            )
            holder_row = await cur.fetchone()

    db_roles: dict[str, str] = {}
    ordered_db_admins: list[str] = []
    for rrow in role_rows:
        if not isinstance(rrow, Mapping):
            continue
        ruid = str(rrow.get("user_id") or "").strip()
        rtier = str(rrow.get("tier") or "").strip().lower()
        if ruid and rtier in _VALID_TIERS:
            db_roles[ruid] = rtier
            if rtier == "admin":
                ordered_db_admins.append(ruid)

    db_member_emails: set[str] = {
        str(r.get("email") or "").strip().lower()
        for r in member_rows
        if isinstance(r, Mapping) and str(r.get("email") or "").strip()
    }
    db_pending_emails: set[str] = {
        str(r.get("email_norm") or "").strip().lower()
        for r in pending_rows
        if isinstance(r, Mapping) and str(r.get("email_norm") or "").strip()
    }
    db_holder: str | None = None
    if isinstance(holder_row, Mapping) and isinstance(holder_row.get("holder_user_id"), str):
        db_holder = holder_row["holder_user_id"].strip() or None

    users_checked = 0
    existing_user_ids: set[str] = set()
    tier_mismatches = 0
    owner_mismatches = 0
    member_status_mismatches = 0
    holder_mismatches = 0
    primary_admin_mismatches = 0

    for urow in user_rows:
        if not isinstance(urow, Mapping):
            continue
        uid = str(urow.get("user_id") or "").strip()
        if not uid or uid == COMPANY_SYSTEM_USER_ID:
            continue
        existing_user_ids.add(uid)
        users_checked += 1
        norm_email = str(urow.get("norm_email") or "").strip().lower()
        db_role = db_roles.get(uid)

        # 1. Calling-user tier (env vs DB)
        if uid in pm_id_set:
            env_tier = "admin"
        elif norm_email and norm_email in allowed_emails:
            env_tier = "internal"
        else:
            env_tier = "external"
        db_tier = db_role if db_role in _VALID_TIERS else "external"
        if env_tier != db_tier:
            tier_mismatches += 1
            log.warning(
                "[TIER_SHADOW_MISMATCH] check=user_tier user_id=%s env=%r db=%r",
                uid[:8],
                env_tier,
                db_tier,
            )

        # 2. Resource-owner classification (env vs DB)
        if uid in pm_id_set:
            env_owner = "admin"
        elif not norm_email:
            env_owner = "unknown"
        elif norm_email in allowed_emails:
            env_owner = "internal"
        else:
            env_owner = "external"

        if db_role in _VALID_TIERS:
            db_owner = db_role
        elif norm_email:
            db_owner = "external"
        else:
            db_owner = "unknown"

        if env_owner != db_owner:
            owner_mismatches += 1
            log.warning(
                "[TIER_SHADOW_MISMATCH] check=owner_tier user_id=%s env=%r db=%r",
                uid[:8],
                env_owner,
                db_owner,
            )

        # 3. Member liveness / admission aligned with today's semantics
        # Today's check_team_member_status_live checks DALTON_ALLOWED_EMAILS ∪ dalton_members,
        # so an allowlist-outside PM evaluates to 'removed' on both sides.
        env_member_status = (
            "active"
            if (norm_email and (norm_email in allowed_emails or norm_email in db_member_emails))
            else "removed"
        )
        has_db_email_membership = bool(
            norm_email and (norm_email in db_pending_emails or norm_email in db_member_emails)
        )
        is_outside_allowlist_pm = (
            uid in pm_id_set and db_role == "admin" and not has_db_email_membership
        )
        if has_db_email_membership or (db_role in _VALID_TIERS and not is_outside_allowlist_pm):
            db_member_status = "active"
        else:
            db_member_status = "removed"

        if env_member_status != db_member_status:
            member_status_mismatches += 1
            log.warning(
                "[TIER_SHADOW_MISMATCH] check=member_status user_id=%s env=%r db=%r",
                uid[:8],
                env_member_status,
                db_member_status,
            )

    # 4. Credential holder & primary admin (skip when PM[0] has not logged in yet)
    pm_0 = pm_ids[0] if pm_ids else None
    holder_skipped = bool(pm_0 is not None and pm_0 not in existing_user_ids)
    if not holder_skipped:
        env_holder = pm_0
        if env_holder != db_holder:
            holder_mismatches += 1
            subject = (env_holder or db_holder or "none")[:8]
            log.warning(
                "[TIER_SHADOW_MISMATCH] check=credential_holder user_id=%s env=%r db=%r",
                subject,
                env_holder,
                db_holder,
            )

        env_primary_admin = pm_0
        if db_holder and db_roles.get(db_holder) == "admin":
            db_primary_admin: str | None = db_holder
        else:
            db_primary_admin = ordered_db_admins[0] if ordered_db_admins else None

        if env_primary_admin != db_primary_admin:
            primary_admin_mismatches += 1
            subject = (env_primary_admin or db_primary_admin or "none")[:8]
            log.warning(
                "[TIER_SHADOW_MISMATCH] check=primary_admin user_id=%s env=%r db=%r",
                subject,
                env_primary_admin,
                db_primary_admin,
            )

    total_mismatches = (
        tier_mismatches
        + owner_mismatches
        + member_status_mismatches
        + holder_mismatches
        + primary_admin_mismatches
    )
    log.info(
        "[TIER_SHADOW_SUMMARY] users_checked=%d mismatches=%d user_tier=%d "
        "owner_tier=%d member_status=%d credential_holder=%d primary_admin=%d holder_skipped=%s",
        users_checked,
        total_mismatches,
        tier_mismatches,
        owner_mismatches,
        member_status_mismatches,
        holder_mismatches,
        primary_admin_mismatches,
        holder_skipped,
    )
    return {
        "users_checked": users_checked,
        "mismatches": total_mismatches,
        "user_tier_mismatches": tier_mismatches,
        "owner_tier_mismatches": owner_mismatches,
        "member_status_mismatches": member_status_mismatches,
        "credential_holder_mismatches": holder_mismatches,
        "primary_admin_mismatches": primary_admin_mismatches,
        "holder_skipped": holder_skipped,
    }


async def run_tier_shadow_audit_loop(
    *,
    interval_s: float = TIER_SHADOW_AUDIT_INTERVAL_S,
    statement_timeout_ms: int = TIER_SHADOW_STATEMENT_TIMEOUT_MS,
    target_logger: logging.Logger | None = None,
) -> None:
    """Run batch tier shadow audit once at startup, then every ``interval_s`` seconds."""
    log = target_logger or logger
    sleep_s = max(1.0, float(interval_s))
    while True:
        try:
            await run_tier_shadow_audit_once(
                statement_timeout_ms=statement_timeout_ms,
                target_logger=log,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning(
                "[TIER_SHADOW_SUMMARY] batch audit skipped due to %s",
                type(exc).__name__,
            )
        await asyncio.sleep(sleep_s)
