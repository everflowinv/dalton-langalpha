"""Unified DB-backed three-tier user identity for Dalton permission gates (Step 2).

All multi-user deployments (``DALTON_AUTH_MODE=supabase`` and ``DALTON_AUTH_MODE=local``)
read member tiers from PostgreSQL (``dalton_user_roles``, ``dalton_credential_holder``,
and ``dalton_members``):

- ``admin`` / ``internal`` / ``external``: read from ``dalton_user_roles``.
- ``company``: ``system:dalton-company`` (resolved before any DB query).
- Single-user passwordless ``oss`` mode: resolves to ``admin`` / ``active``.

Caching & consistency (§3.1, §3.2):
- Positive hits (``admin | internal | external``) are cached in-process for ``5.0s`` with a
  monotonic timestamp fence (``_invalidated_at`` / ``_global_invalidated_at``) so an
  in-flight DB read started before an invalidation never backfills stale data.
- Missing rows and DB exceptions are NEVER cached.
- Any call with ``conn is not None`` or a transactional lock path bypasses the cache.
- Cross-worker invalidations arrive over Redis Pub/Sub channel ``dalton:user_roles:changed``.
- ``get_primary_admin_user_id(_sync/_strict)`` maintains an in-process last-known-good
  ``_last_good: tuple[bool, str | None]`` (updated on every successful DB read, never
  cleared by invalidation broadcasts). On cold-start DB failure with no LKG, non-strict
  variants return ``None`` and ``_strict`` propagates the exception.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Iterable
from typing import Any, Literal

from src.dalton import settings as dalton_settings
from src.dalton.company_identity import (
    COMPANY_SYSTEM_EMAIL,
    COMPANY_SYSTEM_USER_ID,
    is_company_system_user,
)
from src.dalton.settings import (
    is_dalton_auth_enabled,
    is_dalton_local_auth_enabled,
    is_dalton_supabase_auth_enabled,
)

logger = logging.getLogger(__name__)

RoleTier = Literal["admin", "internal", "external"]
UserTier = Literal["admin", "internal", "external", "company"]
# Strict owner-side classification: "unknown" means the roster lookup failed
# or found no user row / empty email, so no isolation rule may be applied.
OwnerTier = Literal["admin", "internal", "external", "company", "unknown"]
TeamMemberStatus = Literal["active", "removed", "lookup_error"]

_VALID_ROLE_TIERS: frozenset[str] = frozenset({"admin", "internal", "external"})

ROLE_CACHE_TTL_S: float = 5.0
ROLE_INVALIDATION_RETENTION_S: float = 60.0
USER_ROLES_CHANGED_CHANNEL: str = "dalton:user_roles:changed"
_PUBSUB_POLL_SECONDS: float = 5.0
_PUBSUB_RETRY_SECONDS: float = 10.0

_role_cache_lock = threading.RLock()
_role_cache: dict[str, tuple[RoleTier, float]] = {}
_invalidated_at: dict[str, float] = {}
_global_invalidated_at: float = 0.0

_primary_admin_lock = threading.RLock()
_last_good: tuple[bool, str | None] = (False, None)

_role_pubsub_task: asyncio.Task[None] | None = None

__all__ = [
    "COMPANY_SYSTEM_EMAIL",
    "COMPANY_SYSTEM_USER_ID",
    "OwnerTier",
    "ROLE_CACHE_TTL_S",
    "TeamMemberStatus",
    "USER_ROLES_CHANGED_CHANNEL",
    "UserTier",
    "check_team_member_status_live",
    "classify_owner_tier",
    "classify_owner_tier_sync",
    "classify_owner_tiers_batch",
    "evaluate_weixin_member_access",
    "get_primary_admin_user_id",
    "get_primary_admin_user_id_strict",
    "get_primary_admin_user_id_sync",
    "get_user_tier",
    "handle_user_roles_changed_message",
    "invalidate_role_cache",
    "is_admin_user",
    "is_admin_user_sync",
    "is_catalog_admin",
    "is_catalog_admin_async",
    "is_internal_or_admin",
    "is_internal_tier",
    "is_team_member_user",
    "list_admin_user_ids",
    "list_admin_user_ids_sync",
    "publish_user_roles_changed",
    "reset_access_tier_caches_for_test",
    "run_user_roles_invalidation_loop",
    "start_user_roles_invalidation_listener",
    "stop_user_roles_invalidation_listener",
]


def _prune_invalidations_locked(now: float) -> None:
    cutoff = now - ROLE_INVALIDATION_RETENTION_S
    if not _invalidated_at:
        return
    stale = [uid for uid, ts in _invalidated_at.items() if ts < cutoff]
    for uid in stale:
        _invalidated_at.pop(uid, None)


def _get_cached_role(uid: str, *, now: float | None = None) -> RoleTier | None:
    ts = time.monotonic() if now is None else float(now)
    with _role_cache_lock:
        entry = _role_cache.get(uid)
        if entry is None:
            return None
        tier, expires_at = entry
        if ts < expires_at:
            return tier
        _role_cache.pop(uid, None)
        return None


def _store_cached_role(uid: str, tier: RoleTier, *, read_started_at: float) -> bool:
    if tier not in _VALID_ROLE_TIERS:
        return False
    with _role_cache_lock:
        fence = max(_global_invalidated_at, _invalidated_at.get(uid, 0.0))
        if read_started_at <= fence:
            return False
        _role_cache[uid] = (tier, read_started_at + ROLE_CACHE_TTL_S)
        return True


def invalidate_role_cache(
    user_id: str | None = None,
    *,
    now: float | None = None,
) -> None:
    """Evict positive role cache entries and advance the monotonic fence timestamp.

    Does NOT clear primary-admin or credential-holder LKG (per §3.2 #2).
    """
    global _global_invalidated_at
    ts = time.monotonic() if now is None else float(now)
    uid = str(user_id or "").strip()
    with _role_cache_lock:
        if not uid or uid == "*":
            _role_cache.clear()
            _global_invalidated_at = max(_global_invalidated_at, ts)
        else:
            _role_cache.pop(uid, None)
            _invalidated_at[uid] = max(_invalidated_at.get(uid, 0.0), ts)
        _prune_invalidations_locked(ts)


def reset_access_tier_caches_for_test() -> None:
    """Reset in-process role cache, monotonic fences, and primary-admin LKG (tests only)."""
    global _global_invalidated_at, _last_good
    with _role_cache_lock:
        _role_cache.clear()
        _invalidated_at.clear()
        _global_invalidated_at = 0.0
    with _primary_admin_lock:
        _last_good = (False, None)


def _record_primary_admin_lkg(value: str | None) -> str | None:
    global _last_good
    with _primary_admin_lock:
        _last_good = (True, value)
    return value


def _get_primary_admin_lkg() -> tuple[bool, str | None]:
    with _primary_admin_lock:
        return _last_good


async def publish_user_roles_changed(user_id: str | None = None) -> None:
    """Best-effort Redis Pub/Sub broadcast on ``dalton:user_roles:changed``."""
    from src.utils.cache.redis_cache import get_cache_client

    cache = get_cache_client()
    if not cache.enabled or not cache.client:
        return
    payload = str(user_id or "").strip() or "*"
    try:
        await cache.client.publish(USER_ROLES_CHANGED_CHANNEL, payload)
    except Exception:
        logger.debug("[access_tiers] failed to publish role invalidation", exc_info=True)


def handle_user_roles_changed_message(payload: Any) -> None:
    """Apply an incoming ``dalton:user_roles:changed`` invalidation payload locally.

    Evicts role & team-member caches and advances the monotonic fence; never clears LKG.
    """
    if isinstance(payload, (bytes, bytearray)):
        raw = payload.decode("utf-8", errors="ignore").strip()
    elif payload is None:
        raw = ""
    else:
        raw = str(payload).strip()
    target = None if (not raw or raw == "*") else raw
    invalidate_role_cache(target)
    try:
        from src.dalton.invites import invalidate_team_members_cache

        invalidate_team_members_cache()
    except Exception:
        pass
    try:
        from src.dalton.credentials import invalidate_local_credential_cache

        invalidate_local_credential_cache()
    except Exception:
        pass


async def _refresh_lkg_after_broadcast() -> None:
    """Best-effort re-read of primary admin & credential holder LKG after a change broadcast."""
    if not is_dalton_auth_enabled():
        return
    try:
        await get_primary_admin_user_id()
    except Exception:
        pass
    try:
        from src.dalton.credentials import get_team_credential_holder_id_async

        await get_team_credential_holder_id_async()
    except Exception:
        pass


async def _listen_user_roles_channel(client: Any) -> None:
    pubsub = client.pubsub()
    try:
        await pubsub.subscribe(USER_ROLES_CHANGED_CHANNEL)
        while True:
            message = await pubsub.get_message(
                ignore_subscribe_messages=True, timeout=_PUBSUB_POLL_SECONDS
            )
            if message:
                handle_user_roles_changed_message(message.get("data"))
                await _refresh_lkg_after_broadcast()
    finally:
        try:
            await pubsub.aclose()
        except Exception:
            pass


async def run_user_roles_invalidation_loop() -> None:
    """Subscribe to Redis ``dalton:user_roles:changed`` via ``get_shared_pubsub_client()``."""
    from src.server.services.workspace_status_pubsub import get_shared_pubsub_client

    while True:
        try:
            client = await get_shared_pubsub_client()
            if client is None:
                await asyncio.sleep(_PUBSUB_RETRY_SECONDS)
                continue
            await _listen_user_roles_channel(client)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "[access_tiers] role invalidation listener error, retrying: %s",
                type(exc).__name__,
            )
        await asyncio.sleep(_PUBSUB_RETRY_SECONDS)


def start_user_roles_invalidation_listener() -> asyncio.Task[None] | None:
    """Start background Redis ``dalton:user_roles:changed`` listener when multi-user auth is on."""
    global _role_pubsub_task
    if not is_dalton_auth_enabled():
        return None
    if _role_pubsub_task is None or _role_pubsub_task.done():
        _role_pubsub_task = asyncio.create_task(
            run_user_roles_invalidation_loop(),
            name="dalton-user-roles-invalidation",
        )
    return _role_pubsub_task


async def stop_user_roles_invalidation_listener() -> None:
    """Cancel and await the background ``dalton:user_roles:changed`` listener."""
    global _role_pubsub_task
    task, _role_pubsub_task = _role_pubsub_task, None
    if task is None:
        return
    task.cancel()
    try:
        await asyncio.gather(task, return_exceptions=True)
    except asyncio.CancelledError:
        pass


def is_invite_pm(user_id: str | None) -> bool:
    """Delegate to ``src.dalton.invites.is_invite_pm`` without top-level circular imports."""
    from src.dalton.invites import is_invite_pm as _invites_is_invite_pm

    return _invites_is_invite_pm(user_id)


def _fetch_local_role_sync(user_id: str) -> RoleTier | None:
    """Read ``dalton_user_roles.tier`` synchronously for non-async callers.

    Returns ``None`` on missing row or any DB failure (fail closed).
    """
    uid = str(user_id or "").strip()
    if not uid:
        return None
    try:
        import psycopg

        from src.server.database.pool import get_db_connection_string

        with psycopg.connect(get_db_connection_string(), connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT tier FROM dalton_user_roles WHERE user_id = %s",
                    (uid,),
                )
                row = cur.fetchone()
        if not row or not row[0]:
            return None
        tier = str(row[0]).strip().lower()
        if tier in _VALID_ROLE_TIERS:
            return tier  # type: ignore[return-value]
        return None
    except Exception as exc:
        logger.warning(
            "_fetch_local_role_sync failed for user_id=%s (fail-closed None): %s",
            uid,
            type(exc).__name__,
        )
        return None


def _fetch_owner_tier_sync_row(user_id: str) -> tuple[RoleTier | None, str, bool]:
    """Single-query sync ``users LEFT JOIN dalton_user_roles``; raises on DB failure."""
    import psycopg

    from src.server.database.pool import get_db_connection_string

    uid = str(user_id or "").strip()
    if not uid:
        return None, "", False
    with psycopg.connect(get_db_connection_string(), connect_timeout=3) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    u.user_id,
                    LOWER(BTRIM(COALESCE(u.email, ''))) AS email,
                    r.tier
                FROM users u
                LEFT JOIN dalton_user_roles r ON r.user_id = u.user_id
                WHERE u.user_id = %s
                """,
                (uid,),
            )
            row = cur.fetchone()
    if not row:
        return None, "", False
    norm_email = str(row[1] or "").strip().lower()
    raw_tier = str(row[2] or "").strip().lower() if row[2] is not None else ""
    tier: RoleTier | None = raw_tier if raw_tier in _VALID_ROLE_TIERS else None  # type: ignore[assignment]
    return tier, norm_email, True


def _list_local_admin_ids_sync() -> list[str]:
    """Return ordered admin user IDs from ``dalton_user_roles`` synchronously (fail-closed ``[]``)."""
    try:
        import psycopg

        from src.server.database.pool import get_db_connection_string

        with psycopg.connect(get_db_connection_string(), connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT user_id FROM dalton_user_roles "
                    "WHERE tier = 'admin' ORDER BY created_at ASC, user_id ASC"
                )
                rows = cur.fetchall()
        return [str(r[0]).strip() for r in rows if r and r[0] and str(r[0]).strip()]
    except Exception as exc:
        logger.warning(
            "_list_local_admin_ids_sync failed (fail-closed []): %s",
            type(exc).__name__,
        )
        return []


_LOCAL_CREDENTIAL_HOLDER_ADMIN_SQL = (
    "SELECT h.holder_user_id "
    "FROM dalton_credential_holder h "
    "JOIN dalton_user_roles r ON r.user_id = h.holder_user_id "
    "WHERE h.singleton_id = 1 AND r.tier = 'admin'"
)
_LOCAL_EARLIEST_ADMIN_SQL = (
    "SELECT user_id FROM dalton_user_roles "
    "WHERE tier = 'admin' ORDER BY created_at ASC, user_id ASC LIMIT 1"
)
_HOLDER_SEALED_SQL = (
    "SELECT holder_sealed FROM dalton_roster_import_state WHERE singleton_id = 1"
)


def _fetch_primary_admin_sync_strict_raw() -> str | None:
    """Query PostgreSQL synchronously for the primary admin; raises on DB error."""
    import psycopg

    from src.server.database.pool import get_db_connection_string

    with psycopg.connect(get_db_connection_string(), connect_timeout=3) as conn:
        with conn.cursor() as cur:
            cur.execute(_LOCAL_CREDENTIAL_HOLDER_ADMIN_SQL)
            holder = cur.fetchone()
            if holder and holder[0] and str(holder[0]).strip():
                return str(holder[0]).strip()
            if is_dalton_supabase_auth_enabled():
                cur.execute(_HOLDER_SEALED_SQL)
                st = cur.fetchone()
                holder_sealed = bool(st[0]) if st and st[0] is not None else False
                if not holder_sealed:
                    pm_ids = dalton_settings.get_configured_pm_user_ids()
                    if pm_ids:
                        return pm_ids[0]
            cur.execute(_LOCAL_EARLIEST_ADMIN_SQL)
            row = cur.fetchone()
            if row and row[0] and str(row[0]).strip():
                return str(row[0]).strip()
    return None


def _fetch_local_primary_admin_sync() -> str | None:
    """Return the primary administrator from PostgreSQL synchronously (with LKG fallback)."""
    try:
        resolved = _fetch_primary_admin_sync_strict_raw()
        return _record_primary_admin_lkg(resolved)
    except Exception as exc:
        has_lkg, lkg_val = _get_primary_admin_lkg()
        if has_lkg:
            logger.warning(
                "_fetch_local_primary_admin_sync failed (%s); returning last-known-good primary admin",
                type(exc).__name__,
            )
            return lkg_val
        logger.warning(
            "_fetch_local_primary_admin_sync failed (cold start, returning None): %s",
            type(exc).__name__,
        )
        return None


def is_internal_tier(user_tier: str | None) -> bool:
    """Return True when ``user_tier`` is an internal member tier (``admin`` or ``internal``)."""
    return (user_tier or "").strip().lower() in ("admin", "internal")


async def _get_role_async_cached(uid: str, *, conn: Any = None) -> RoleTier | None:
    """Read ``dalton_user_roles.tier`` using the 5s fenced positive cache when ``conn is None``."""
    from src.dalton.auth.roles import get_user_role

    if conn is None:
        cached = _get_cached_role(uid)
        if cached is not None:
            return cached
        read_started_at = time.monotonic()
        role = await get_user_role(uid)
        if role in _VALID_ROLE_TIERS:
            _store_cached_role(uid, role, read_started_at=read_started_at)
            return role
        return None
    role = await get_user_role(uid, conn=conn)
    return role if role in _VALID_ROLE_TIERS else None


async def is_admin_user(
    user_id: str | None,
    *,
    include_config_defaults: bool = False,
    conn: Any = None,
) -> bool:
    """Return True when ``user_id`` is an administrator in ``dalton_user_roles``."""
    uid = str(user_id or "").strip()
    if not uid or is_company_system_user(uid):
        return False
    if dalton_settings.is_dalton_single_user_oss_mode():
        if include_config_defaults:
            return uid in set(dalton_settings.get_dalton_settings().pm_user_ids)
        return False
    if is_dalton_auth_enabled():
        try:
            return await _get_role_async_cached(uid, conn=conn) == "admin"
        except Exception as exc:
            logger.warning(
                "is_admin_user role lookup failed for user_id=%s (treated as False): %s",
                uid,
                type(exc).__name__,
            )
            return False
    return False


def is_admin_user_sync(
    user_id: str | None,
    *,
    include_config_defaults: bool = False,
) -> bool:
    """Synchronous counterpart of :func:`is_admin_user` for non-async callers."""
    uid = str(user_id or "").strip()
    if not uid or is_company_system_user(uid):
        return False
    if dalton_settings.is_dalton_single_user_oss_mode():
        if include_config_defaults:
            return uid in set(dalton_settings.get_dalton_settings().pm_user_ids)
        return False
    if is_dalton_auth_enabled():
        cached = _get_cached_role(uid)
        if cached is not None:
            return cached == "admin"
        read_started_at = time.monotonic()
        role = _fetch_local_role_sync(uid)
        if role in _VALID_ROLE_TIERS:
            _store_cached_role(uid, role, read_started_at=read_started_at)
            return role == "admin"
        return False
    return False


def is_catalog_admin(user_id: str | None) -> bool:
    """Delegate to the unified 3-auth-mode catalog admin guard (``local``/``supabase``/``oss``)."""
    from src.dalton.credentials import is_catalog_admin as _cred_is_catalog_admin

    return _cred_is_catalog_admin(user_id)


async def is_catalog_admin_async(user_id: str | None, *, conn: Any = None) -> bool:
    """Async counterpart of :func:`is_catalog_admin`."""
    from src.dalton.credentials import is_catalog_admin_async as _cred_is_catalog_admin_async

    return await _cred_is_catalog_admin_async(user_id, conn=conn)


async def list_admin_user_ids(
    *,
    include_config_defaults: bool = False,
    conn: Any = None,
) -> list[str]:
    """Return ordered administrator ``user_id`` values from ``dalton_user_roles``."""
    if dalton_settings.is_dalton_single_user_oss_mode():
        if include_config_defaults:
            return [
                str(u).strip()
                for u in dalton_settings.get_dalton_settings().pm_user_ids
                if str(u).strip()
            ]
        return []
    if is_dalton_auth_enabled():
        try:
            from src.dalton.auth.roles import (
                get_credential_holder_id,
                list_admin_user_ids as _list_db_admins,
            )

            admins = await _list_db_admins(conn=conn)
            holder = await get_credential_holder_id(conn=conn)
            if holder and holder in admins and admins[0] != holder:
                admins = [holder, *[u for u in admins if u != holder]]
            return admins
        except Exception as exc:
            logger.warning(
                "list_admin_user_ids lookup failed (treated as []): %s",
                type(exc).__name__,
            )
            return []
    return []


def list_admin_user_ids_sync(*, include_config_defaults: bool = False) -> list[str]:
    """Synchronous counterpart of :func:`list_admin_user_ids`."""
    if dalton_settings.is_dalton_single_user_oss_mode():
        if include_config_defaults:
            return [
                str(u).strip()
                for u in dalton_settings.get_dalton_settings().pm_user_ids
                if str(u).strip()
            ]
        return []
    if is_dalton_auth_enabled():
        admins = _list_local_admin_ids_sync()
        holder = _fetch_local_primary_admin_sync()
        if holder and holder in admins and admins[0] != holder:
            admins = [holder, *[u for u in admins if u != holder]]
        return admins
    return []


async def _resolve_primary_admin_async_raw(*, conn: Any = None) -> str | None:
    from src.dalton.auth.roles import (
        get_credential_holder_id,
        get_roster_import_state,
        get_user_role,
        list_admin_user_ids as _list_db_admins,
    )

    holder = await get_credential_holder_id(conn=conn)
    if holder and await get_user_role(holder, conn=conn) == "admin":
        return holder
    if is_dalton_supabase_auth_enabled():
        st = await get_roster_import_state(conn=conn)
        holder_sealed = bool((st or {}).get("holder_sealed"))
        if not holder_sealed:
            pm_ids = dalton_settings.get_configured_pm_user_ids()
            if pm_ids:
                return pm_ids[0]
    admins = await _list_db_admins(conn=conn)
    return admins[0] if admins else None


async def get_primary_admin_user_id_strict(*, conn: Any = None) -> str | None:
    """Return the primary administrator ``user_id`` with LKG fallback on transient errors.

    - Updates in-process ``_last_good`` on every successful DB lookup.
    - When a DB lookup fails and an LKG exists, logs a warning and returns LKG.
    - On cold-start DB failure (no LKG yet), propagates the database exception so callers
      (such as the data-task scheduler) can distinguish DB outages from missing config.
    """
    if not is_dalton_auth_enabled():
        return None
    try:
        resolved = await _resolve_primary_admin_async_raw(conn=conn)
        return _record_primary_admin_lkg(resolved)
    except Exception as exc:
        has_lkg, lkg_val = _get_primary_admin_lkg()
        if has_lkg:
            logger.warning(
                "get_primary_admin_user_id_strict lookup failed (%s); returning last-known-good primary admin",
                type(exc).__name__,
            )
            return lkg_val
        raise


async def get_primary_admin_user_id(*, conn: Any = None) -> str | None:
    """Return the primary administrator / team holder ``user_id`` with LKG fallback.

    - Updates in-process ``_last_good`` on every successful DB read.
    - On DB failure: returns LKG if available, else ``None`` on cold start.
    """
    if not is_dalton_auth_enabled():
        return None
    try:
        resolved = await _resolve_primary_admin_async_raw(conn=conn)
        return _record_primary_admin_lkg(resolved)
    except Exception as exc:
        has_lkg, lkg_val = _get_primary_admin_lkg()
        if has_lkg:
            logger.warning(
                "get_primary_admin_user_id lookup failed (%s); returning last-known-good primary admin",
                type(exc).__name__,
            )
            return lkg_val
        logger.warning(
            "get_primary_admin_user_id lookup failed (cold start, treated as None): %s",
            type(exc).__name__,
        )
        return None


def _fetch_local_primary_admin_on_sa_conn(
    sa_conn: Any,
    *,
    allow_unsealed_env_fallback: bool | None = None,
) -> str | None:
    """Resolve the primary admin on an existing SQLAlchemy sync connection (Alembic migrations).

    Always probes ``to_regclass('public.dalton_roster_import_state')`` before reading it
    so running ``d068`` before ``d073`` on an empty database never queries an absent table.
    """
    import sqlalchemy as sa

    def _exists(tbl: str) -> bool:
        row = sa_conn.execute(
            sa.text("SELECT to_regclass(:name)"),
            {"name": f"public.{tbl}"},
        ).fetchone()
        return row is not None and row[0] is not None

    if _exists("dalton_credential_holder") and _exists("dalton_user_roles"):
        holder = sa_conn.execute(sa.text(_LOCAL_CREDENTIAL_HOLDER_ADMIN_SQL)).fetchone()
        if holder is not None and holder[0] and str(holder[0]).strip():
            return str(holder[0]).strip()

    use_unsealed_fallback = (
        is_dalton_supabase_auth_enabled()
        if allow_unsealed_env_fallback is None
        else bool(allow_unsealed_env_fallback)
    )
    if use_unsealed_fallback:
        holder_sealed = False
        if _exists("dalton_roster_import_state"):
            st = sa_conn.execute(sa.text(_HOLDER_SEALED_SQL)).fetchone()
            holder_sealed = bool(st[0]) if st is not None and st[0] is not None else False
        if not holder_sealed:
            pm_ids = dalton_settings.get_configured_pm_user_ids()
            if pm_ids:
                return pm_ids[0]

    if _exists("dalton_user_roles"):
        row = sa_conn.execute(sa.text(_LOCAL_EARLIEST_ADMIN_SQL)).fetchone()
        if row is not None and row[0] and str(row[0]).strip():
            return str(row[0]).strip()
    return None


def get_primary_admin_user_id_sync(*, sa_conn: Any = None) -> str | None:
    """Synchronous counterpart of :func:`get_primary_admin_user_id`.

    When ``sa_conn`` is provided, queries run inside that SQLAlchemy connection's
    transaction (used by Alembic migrations such as ``d068``) with ``to_regclass``
    table-existence probing.
    """
    if sa_conn is not None:
        if not is_dalton_auth_enabled():
            return None
        return _fetch_local_primary_admin_on_sa_conn(sa_conn)
    if not is_dalton_auth_enabled():
        return None
    return _fetch_local_primary_admin_sync()


async def is_team_member_user(
    user_id: str | None,
    *,
    email: str | None = None,
    conn: Any = None,
) -> bool:
    """Return True when the user is an active member of this Dalton deployment."""
    uid = str(user_id or "").strip()
    if not uid or is_company_system_user(uid):
        return False
    if dalton_settings.is_dalton_single_user_oss_mode():
        return True
    status = await check_team_member_status_live(uid, email=email, conn=conn)
    return status == "active"


async def check_team_member_status_live(
    user_id: str | None,
    *,
    email: str | None = None,
    conn: Any = None,
) -> TeamMemberStatus:
    """Three-state live roster check (``active`` | ``removed`` | ``lookup_error``).

    Never uses in-process caches and preserves DB failures as ``"lookup_error"``:
    - Single-user passwordless ``oss`` mode: ``"active"``.
    - ``local`` mode: active iff ``user_id`` has a row in ``dalton_user_roles``.
    - ``supabase`` mode: active iff ``user_id`` has a row in ``dalton_user_roles`` OR
      ``users.email`` (``LOWER(BTRIM(...))``) matches a row in ``dalton_members``;
      no role row and not in ``dalton_members`` returns ``"removed"`` (§3.2 #1).
    """
    uid = str(user_id or "").strip()
    if not uid or is_company_system_user(uid):
        return "removed"
    if dalton_settings.is_dalton_single_user_oss_mode():
        return "active"

    try:
        from src.dalton.auth.roles import get_user_role

        role = (
            await get_user_role(uid, conn=conn)
            if conn is not None
            else await get_user_role(uid)
        )
    except Exception as exc:
        logger.warning(
            "check_team_member_status_live role lookup failed for user_id=%s: %s",
            uid,
            type(exc).__name__,
        )
        return "lookup_error"

    if role in _VALID_ROLE_TIERS:
        return "active"

    if is_dalton_local_auth_enabled():
        return "removed"

    resolved_email = str(email or "").strip().lower()
    if not resolved_email:
        try:
            from src.server.database.user import get_user

            user = (
                await get_user(uid, conn=conn)
                if conn is not None
                else await get_user(uid)
            )
        except Exception as exc:
            logger.warning(
                "check_team_member_status_live get_user failed for user_id=%s: %s",
                uid,
                type(exc).__name__,
            )
            return "lookup_error"
        resolved_email = str((user or {}).get("email") or "").strip().lower()
    if not resolved_email:
        return "removed"

    try:
        from src.dalton.database.members import get_member_by_email

        member_row = (
            await get_member_by_email(resolved_email, conn=conn)
            if conn is not None
            else await get_member_by_email(resolved_email)
        )
        return "active" if member_row is not None else "removed"
    except Exception as exc:
        logger.warning(
            "check_team_member_status_live member DB lookup failed for user_id=%s: %s",
            uid,
            type(exc).__name__,
        )
        return "lookup_error"


def evaluate_weixin_member_access(
    user_tier: str | None,
    *,
    channel_enabled: bool,
    db_allow_external: bool | None,
) -> tuple[bool, str | None]:
    """Evaluate per-tier Weixin channel access (§3.1 (2), D15)."""
    from src.dalton.capabilities import CapabilityId, has_capability

    if not has_capability(CapabilityId.CHANNEL_WEIXIN) or not bool(channel_enabled):
        return False, "weixin_channel_disabled"
    tier = str(user_tier or "").strip().lower()
    if tier in ("admin", "internal"):
        return True, None
    if tier == "external":
        eff_ext = (
            bool(db_allow_external)
            if db_allow_external is not None
            else bool(dalton_settings.get_dalton_config().weixin.allow_external)
        )
        if eff_ext:
            return True, None
        return False, "external_access_disabled"
    return False, "member_not_allowed"


def classify_owner_tier_sync(owner_id: str | None, owner_email: Any = None) -> OwnerTier:
    """Synchronous strict owner-tier classification (fail closed to ``unknown``).

    Single-query ``users LEFT JOIN dalton_user_roles`` (with 5s fenced positive cache):
    - Role row present -> ``r.tier`` (cached).
    - No role row & non-empty email -> ``'external'`` (not cached).
    - No ``users`` row, empty email, or DB error -> ``'unknown'`` (not cached).
    """
    uid = str(owner_id or "").strip()
    if not uid:
        return "unknown"
    if is_company_system_user(uid):
        return "company"
    if dalton_settings.is_dalton_single_user_oss_mode():
        return "admin"
    cached = _get_cached_role(uid)
    if cached is not None:
        return cached
    read_started_at = time.monotonic()
    try:
        tier, db_email, user_exists = _fetch_owner_tier_sync_row(uid)
    except Exception:
        return "unknown"
    if tier in _VALID_ROLE_TIERS:
        _store_cached_role(uid, tier, read_started_at=read_started_at)
        return tier
    if user_exists and db_email:
        return "external"
    return "unknown"


async def get_user_tier(user_id: str | None, *, conn: Any = None) -> UserTier:
    """Resolve a user's access tier from ``dalton_user_roles``; fail closed to ``external``."""
    uid = str(user_id or "").strip()
    if not uid:
        return "external"
    if is_company_system_user(uid):
        return "company"
    if dalton_settings.is_dalton_single_user_oss_mode():
        return "admin"
    try:
        role = await _get_role_async_cached(uid, conn=conn)
        if role in _VALID_ROLE_TIERS:
            return role
    except Exception as exc:
        logger.warning(
            "get_user_tier lookup failed for user_id=%s (treated as external): %s",
            uid,
            type(exc).__name__,
        )
    return "external"


async def is_internal_or_admin(user_id: str | None, *, conn: Any = None) -> bool:
    """Return True when ``user_id`` resolves to ``admin`` or ``internal`` tier.

    Fails closed to ``external`` (``False``) on missing user_id or any error
    from ``get_user_tier``.
    """
    uid = str(user_id or "").strip()
    if not uid:
        return False
    try:
        tier = await get_user_tier(uid, conn=conn) if conn is not None else await get_user_tier(uid)
    except Exception as exc:
        logger.warning(
            "is_internal_or_admin tier check failed for user_id=%s (treated as external): %s",
            uid,
            type(exc).__name__,
        )
        return False
    return tier in ("admin", "internal")


async def classify_owner_tier(owner_id: str | None, *, conn: Any = None) -> OwnerTier:
    """Strictly classify a resource owner via single-query ``users LEFT JOIN dalton_user_roles``.

    - Role row present -> ``r.tier`` (positive hits cached 5s with fence when ``conn is None``).
    - No role row + ``users`` row with non-empty email -> ``'external'`` (not cached).
    - No ``users`` row, empty email, or DB failure -> ``'unknown'`` (not cached).
    """
    uid = str(owner_id or "").strip()
    if not uid:
        return "unknown"
    if is_company_system_user(uid):
        return "company"
    if dalton_settings.is_dalton_single_user_oss_mode():
        return "admin"
    if conn is None:
        cached = _get_cached_role(uid)
        if cached is not None:
            return cached
    read_started_at = time.monotonic()
    try:
        from src.dalton.auth.roles import get_owner_tier_row

        tier, norm_email, user_exists = (
            await get_owner_tier_row(uid, conn=conn)
            if conn is not None
            else await get_owner_tier_row(uid)
        )
    except Exception as exc:
        logger.warning(
            "classify_owner_tier lookup failed for user_id=%s (treated as unknown): %s",
            uid,
            type(exc).__name__,
        )
        return "unknown"
    if tier in _VALID_ROLE_TIERS:
        if conn is None:
            _store_cached_role(uid, tier, read_started_at=read_started_at)
        return tier
    if user_exists and norm_email:
        return "external"
    return "unknown"


async def classify_owner_tiers_batch(
    owner_ids: Iterable[str | None],
    *,
    conn: Any = None,
) -> dict[str, OwnerTier]:
    """Batch-classify resource owners asynchronously via one ``users LEFT JOIN dalton_user_roles`` query."""
    result: dict[str, OwnerTier] = {}
    to_query: list[str] = []
    for raw in owner_ids:
        uid = str(raw or "").strip()
        if not uid or uid in result:
            continue
        if is_company_system_user(uid):
            result[uid] = "company"
        elif dalton_settings.is_dalton_single_user_oss_mode():
            result[uid] = "admin"
        elif conn is None:
            cached = _get_cached_role(uid)
            if cached is not None:
                result[uid] = cached
            else:
                to_query.append(uid)
        else:
            to_query.append(uid)
    if not to_query:
        return result

    read_started_at = time.monotonic()
    try:
        from src.dalton.auth.roles import get_owner_tier_rows_batch

        rows = (
            await get_owner_tier_rows_batch(to_query, conn=conn)
            if conn is not None
            else await get_owner_tier_rows_batch(to_query)
        )
    except Exception as exc:
        logger.warning(
            "classify_owner_tiers_batch lookup failed (treated as unknown): %s",
            type(exc).__name__,
        )
        for uid in to_query:
            result[uid] = "unknown"
        return result

    for uid in to_query:
        entry = rows.get(uid)
        if entry is None:
            result[uid] = "unknown"
            continue
        tier, norm_email = entry
        if tier in _VALID_ROLE_TIERS:
            if conn is None:
                _store_cached_role(uid, tier, read_started_at=read_started_at)
            result[uid] = tier
        elif norm_email:
            result[uid] = "external"
        else:
            result[uid] = "unknown"
    return result
