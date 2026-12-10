"""Cached, monotonic-fenced member-removal access gate backed by ``dalton_member_removals``.

Multi-worker contract (``src/server/AGENTS.md`` & ``docs/dalton/design/member-removal.md``):
- PostgreSQL ``dalton_member_removals`` is the single authoritative truth for active
  blocking phases (``transferring | sealed | trashed | purging``).
- Per-worker in-process cache accelerates repeated read checks for ``REMOVAL_CACHE_TTL_S``
  (5.0s) and uses a monotonic timestamp fence (``_invalidated_at`` / ``_global_invalidated_at``)
  so an in-flight DB read started before an invalidation never backfills stale state.
- Any call passing ``conn is not None`` (transactional login/refresh/session paths)
  or ``bypass_cache=True`` reads PostgreSQL directly and skips the cache.
- Database exceptions are NEVER cached and fail closed with HTTP 503 on enforcement paths.
- Cross-worker invalidations broadcast over Redis Pub/Sub channel ``dalton:user_roles:changed``
  (matching ``src/dalton/access_tiers.py``) and immediately wake registered SSE/WS monitors.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import logging
import threading
import time
from typing import Any

from fastapi import HTTPException

from src.dalton.company_identity import is_company_system_user
from src.dalton.database import member_removals as member_removals_db
from src.dalton.settings import is_dalton_auth_enabled

logger = logging.getLogger(__name__)

REMOVAL_CACHE_TTL_S: float = 5.0
REMOVAL_INVALIDATION_RETENTION_S: float = 60.0
MEMBER_REMOVAL_CHANGED_CHANNEL: str = "dalton:user_roles:changed"

MEMBER_REMOVAL_FORBIDDEN_DETAIL: str = "Member access has been revoked"
MEMBER_REMOVAL_UNAVAILABLE_DETAIL: str = "Authentication service temporarily unavailable"
_MEMBER_NOT_REMOVED_STATE_KEY: str = "dalton_member_removal_admitted_user"

_cache_lock = threading.RLock()
_removal_cache: dict[str, tuple[str | None, float]] = {}
_invalidated_at: dict[str, float] = {}
_global_invalidated_at: float = 0.0

_wake_lock = threading.RLock()
_wake_events: dict[str, set[tuple[asyncio.AbstractEventLoop | None, asyncio.Event]]] = {}

__all__ = [
    "MEMBER_REMOVAL_CHANGED_CHANNEL",
    "MEMBER_REMOVAL_FORBIDDEN_DETAIL",
    "MEMBER_REMOVAL_UNAVAILABLE_DETAIL",
    "REMOVAL_CACHE_TTL_S",
    "admit_member_not_removed",
    "any_user_access_revoked",
    "get_invalidation_epoch",
    "get_user_active_removal_phase",
    "handle_member_removal_changed_message",
    "invalidate_member_removal_cache",
    "is_member_removal_checked_for_request",
    "is_user_access_revoked",
    "note_member_removal_checked",
    "publish_member_removal_changed",
    "register_revocation_wake_event",
    "require_member_access_not_revoked",
    "require_member_sync_not_revoked",
    "reset_member_removal_cache_for_test",
    "serialized_auth_sync_tx",
    "unregister_revocation_wake_event",
]


def _monotonic() -> float:
    return time.monotonic()


def _prune_invalidations_locked(now: float) -> None:
    cutoff = now - REMOVAL_INVALIDATION_RETENTION_S
    if not _invalidated_at:
        return
    stale = [uid for uid, ts in _invalidated_at.items() if ts < cutoff]
    for uid in stale:
        _invalidated_at.pop(uid, None)


def _get_cached_removal_phase(
    uid: str, *, now: float | None = None
) -> tuple[bool, str | None]:
    ts = _monotonic() if now is None else float(now)
    with _cache_lock:
        entry = _removal_cache.get(uid)
        if entry is None:
            return False, None
        phase, expires_at = entry
        if ts < expires_at:
            return True, phase
        _removal_cache.pop(uid, None)
        return False, None


def _store_cached_removal_phase(
    uid: str,
    phase: str | None,
    *,
    read_started_at: float,
) -> bool:
    with _cache_lock:
        fence = max(_global_invalidated_at, _invalidated_at.get(uid, 0.0))
        if read_started_at <= fence:
            return False
        _removal_cache[uid] = (phase, read_started_at + REMOVAL_CACHE_TTL_S)
        return True


def get_invalidation_epoch(user_id: str | None) -> float:
    """Return the latest monotonic invalidation timestamp affecting ``user_id``."""
    uid = str(user_id or "").strip()
    with _cache_lock:
        if not uid:
            return _global_invalidated_at
        return max(_global_invalidated_at, _invalidated_at.get(uid, 0.0))


def register_revocation_wake_event(user_id: str, event: asyncio.Event) -> None:
    """Register an ``asyncio.Event`` to be signalled when ``user_id`` (or ``*``) is invalidated."""
    uid = str(user_id or "").strip()
    if not uid:
        return
    try:
        loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    with _wake_lock:
        _wake_events.setdefault(uid, set()).add((loop, event))


def unregister_revocation_wake_event(user_id: str, event: asyncio.Event) -> None:
    """Remove a previously registered wake event."""
    uid = str(user_id or "").strip()
    if not uid:
        return
    with _wake_lock:
        entries = _wake_events.get(uid)
        if not entries:
            return
        to_drop = [pair for pair in entries if pair[1] is event]
        for pair in to_drop:
            entries.discard(pair)
        if not entries:
            _wake_events.pop(uid, None)


def _signal_wake_events(uid: str | None) -> None:
    with _wake_lock:
        if not uid or uid == "*":
            targets = [pair for pairs in _wake_events.values() for pair in pairs]
        else:
            targets = list(_wake_events.get(uid, ()))
    if not targets:
        return
    try:
        running_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    for loop, event in targets:
        if loop is not None and loop is not running_loop and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(event.set)
                continue
            except RuntimeError:
                pass
        event.set()


def invalidate_member_removal_cache(
    user_id: str | None = None,
    *,
    now: float | None = None,
) -> None:
    """Evict cached removal state, advance the monotonic fence, and wake live stream monitors."""
    global _global_invalidated_at
    ts = _monotonic() if now is None else float(now)
    uid = str(user_id or "").strip()
    with _cache_lock:
        if not uid or uid == "*":
            _removal_cache.clear()
            _global_invalidated_at = max(_global_invalidated_at, ts)
        else:
            _removal_cache.pop(uid, None)
            _invalidated_at[uid] = max(_invalidated_at.get(uid, 0.0), ts)
        _prune_invalidations_locked(ts)
    _signal_wake_events(None if (not uid or uid == "*") else uid)


def reset_member_removal_cache_for_test() -> None:
    """Reset in-process removal cache, monotonic fences, and wake events (tests only)."""
    global _global_invalidated_at
    with _cache_lock:
        _removal_cache.clear()
        _invalidated_at.clear()
        _global_invalidated_at = 0.0
    with _wake_lock:
        _wake_events.clear()


async def publish_member_removal_changed(user_id: str | None = None) -> None:
    """Best-effort Redis Pub/Sub broadcast on ``dalton:user_roles:changed``."""
    from src.utils.cache.redis_cache import get_cache_client

    cache = get_cache_client()
    if not cache.enabled or not cache.client:
        return
    payload = str(user_id or "").strip() or "*"
    try:
        await cache.client.publish(MEMBER_REMOVAL_CHANGED_CHANNEL, payload)
    except Exception:
        logger.debug(
            "[member_removal_state] failed to publish removal invalidation",
            exc_info=True,
        )


def handle_member_removal_changed_message(payload: Any) -> None:
    """Apply an incoming invalidation payload locally and evict the positive roster cache."""
    if isinstance(payload, (bytes, bytearray)):
        raw = payload.decode("utf-8", errors="ignore").strip()
    elif payload is None:
        raw = ""
    else:
        raw = str(payload).strip()
    target = None if (not raw or raw == "*") else raw
    invalidate_member_removal_cache(target)
    try:
        from src.dalton.invites import invalidate_team_members_cache

        invalidate_team_members_cache()
    except Exception:
        pass


async def get_user_active_removal_phase(
    user_id: str | None,
    *,
    conn: Any = None,
    bypass_cache: bool = False,
) -> str | None:
    """Return the active blocking removal phase for ``user_id`` (or ``None`` if active).

    - Transactional callers (``conn is not None``) always read PostgreSQL directly and
      never read or mutate the process-local cache.
    - Non-transactional callers use the 5s monotonic-fenced cache unless ``bypass_cache=True``.
    - DB exceptions are never cached and propagate to the caller.
    """
    uid = str(user_id or "").strip()
    if not uid or is_company_system_user(uid):
        return None

    if conn is not None:
        return await member_removals_db.get_active_removal_phase(uid, conn=conn)

    if not bypass_cache:
        hit, cached_phase = _get_cached_removal_phase(uid)
        if hit:
            return cached_phase

    read_started_at = _monotonic()
    phase = await member_removals_db.get_active_removal_phase(uid)
    _store_cached_removal_phase(uid, phase, read_started_at=read_started_at)
    return phase


async def is_user_access_revoked(
    user_id: str | None,
    *,
    conn: Any = None,
    bypass_cache: bool = False,
) -> bool:
    """Return True iff ``user_id`` is currently in an active blocking removal phase."""
    return (
        await get_user_active_removal_phase(
            user_id, conn=conn, bypass_cache=bypass_cache
        )
        is not None
    )


async def any_user_access_revoked(
    *user_ids: str | None,
    on_error: Callable[[str], Exception] | None = None,
    context: str = "",
    refusal_log: str | None = None,
    log: logging.Logger | None = None,
) -> bool:
    """Return True if any non-empty user in ``user_ids`` is in an active blocking removal phase.

    On ledger lookup errors:
    - If ``on_error`` is provided, raises ``on_error(msg)`` chained from the underlying error.
    - Otherwise fails closed by logging a warning and returning ``True``.
    """
    active_log = log or logger
    try:
        for raw_uid in user_ids:
            uid = str(raw_uid or "").strip()
            if uid and await is_user_access_revoked(uid):
                if refusal_log:
                    active_log.info(refusal_log)
                return True
    except Exception as exc:
        if on_error is not None:
            raise on_error(f"member removal state unreadable: {exc}") from exc
        active_log.warning(
            "Failed to verify member removal ledger%s (fail-closed)",
            f" for {context}" if context else "",
            exc_info=True,
        )
        return True
    return False


async def require_member_access_not_revoked(
    user_id: str | None,
    *,
    conn: Any = None,
    bypass_cache: bool = False,
    detail: str = MEMBER_REMOVAL_FORBIDDEN_DETAIL,
) -> None:
    """Raise HTTP 403 if ``user_id`` is in a blocking removal phase; fail closed (503) on DB errors."""
    uid = str(user_id or "").strip()
    if not uid or is_company_system_user(uid):
        return
    try:
        revoked = await is_user_access_revoked(
            uid, conn=conn, bypass_cache=bypass_cache
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(
            "Failed to verify member removal ledger for user_id=%s (fail-closed 503): %s",
            uid,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail=MEMBER_REMOVAL_UNAVAILABLE_DETAIL,
        ) from exc
    if revoked:
        raise HTTPException(status_code=403, detail=detail)


def note_member_removal_checked(request: Any, user_id: str | None) -> None:
    """Record on ``request.scope['state']`` that ``user_id`` passed the removal gate in this request."""
    uid = str(user_id or "").strip()
    if request is None or not uid:
        return
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict):
        state = scope.setdefault("state", {})
        if isinstance(state, dict):
            state[_MEMBER_NOT_REMOVED_STATE_KEY] = uid


def is_member_removal_checked_for_request(
    request: Any, user_id: str | None
) -> bool:
    """Return True if ``user_id`` already passed the removal gate on ``request``."""
    uid = str(user_id or "").strip()
    if request is None or not uid:
        return False
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict):
        state = scope.get("state")
        if isinstance(state, dict) and state.get(_MEMBER_NOT_REMOVED_STATE_KEY) == uid:
            return True
    return False


async def admit_member_not_removed(
    user_id: str | None,
    *,
    request: Any = None,
) -> None:
    """Upstream admission hook: reject removed/sealed members when Dalton multi-user auth is enabled."""
    if not is_dalton_auth_enabled():
        return
    uid = str(user_id or "").strip()
    if not uid or is_company_system_user(uid):
        return
    if is_member_removal_checked_for_request(request, uid):
        return
    await require_member_access_not_revoked(uid)
    note_member_removal_checked(request, uid)


async def require_member_sync_not_revoked(
    *,
    user_id: str | None = None,
    email: str | None = None,
    conn: Any = None,
    detail: str = MEMBER_REMOVAL_FORBIDDEN_DETAIL,
) -> None:
    """Block ``/auth/sync`` from recreating or reseeding a user or email in the removal ledger."""
    if not is_dalton_auth_enabled():
        return
    uid = str(user_id or "").strip()
    if uid and not is_company_system_user(uid):
        await require_member_access_not_revoked(
            uid,
            conn=conn,
            bypass_cache=True,
            detail=detail,
        )
    norm_email = str(email or "").strip().lower()
    if not norm_email:
        return
    try:
        phase = await member_removals_db.get_active_removal_phase_by_email(
            norm_email, conn=conn
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(
            "Failed to verify member removal ledger by email (fail-closed 503): %s",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail=MEMBER_REMOVAL_UNAVAILABLE_DETAIL,
        ) from exc
    if phase is not None:
        raise HTTPException(status_code=403, detail=detail)


@asynccontextmanager
async def serialized_auth_sync_tx(
    *,
    user_id: str,
    email: str | None = None,
) -> AsyncIterator[Any]:
    """Serialize ``/auth/sync`` writes against Phase 1 removal under ``account_advisory_lock_key``."""
    if not is_dalton_auth_enabled():
        yield None
        return
    uid = str(user_id or "").strip()
    if not uid or is_company_system_user(uid):
        yield None
        return

    from src.dalton.auth.sessions import account_advisory_lock_key
    from src.server.database.pool import get_db_connection

    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (account_advisory_lock_key(uid),),
                )
            await require_member_sync_not_revoked(
                user_id=uid,
                email=email,
                conn=conn,
            )
            yield conn
