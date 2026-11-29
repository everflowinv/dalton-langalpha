"""Lightweight per-worker applied-revision heartbeat reporting and aggregation.

Each backend worker records its own ``(applied_revision, unapplied, ts)`` in a
shared Redis hash whenever it finishes boot loading, refreshes deployment
settings, fails a refresh, or serves the admin status GET. ``GET`` aggregates
every active worker whose heartbeat is within ``WORKER_HEARTBEAT_TTL_SECONDS``
and only clears ``pending_apply`` once all active workers have reached the
target revision with no pending unapplied state.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import time
from typing import Any

from src.utils.cache.redis_cache import get_cache_client

logger = logging.getLogger(__name__)

WORKER_APPLIED_HASH_KEY = "dalton:deployment_settings:worker_applied"
# Follow loop refreshes every 60s; a 3-minute TTL keeps active workers visible
# while allowing crashed or replaced workers to age out automatically.
WORKER_HEARTBEAT_TTL_SECONDS = 180.0

_worker_pid: int | None = None
_worker_token: str | None = None


def get_worker_id() -> str:
    """Return a fork-safe unique identifier for the current worker process."""
    global _worker_pid, _worker_token
    pid = os.getpid()
    if _worker_pid != pid or _worker_token is None:
        _worker_pid = pid
        _worker_token = secrets.token_hex(4)
    return f"{socket.gethostname()}:{pid}:{_worker_token}"


def _decode_str(raw: Any) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _encode_worker_entry(*, applied_revision: int, unapplied: bool, ts: float) -> str:
    return json.dumps(
        {
            "applied_revision": int(applied_revision),
            "unapplied": bool(unapplied),
            "ts": float(ts),
        },
        separators=(",", ":"),
    )


def _parse_worker_entry(raw: Any) -> tuple[int, bool, float] | None:
    try:
        data = json.loads(_decode_str(raw))
        if not isinstance(data, dict):
            return None
        rev = int(data["applied_revision"])
        unapplied = bool(data.get("unapplied", False))
        ts = float(data["ts"])
        if rev < 0:
            return None
        return rev, unapplied, ts
    except (ValueError, TypeError, KeyError):
        return None


async def report_worker_applied_state(
    *,
    applied_revision: int,
    unapplied: bool = False,
    worker_id: str | None = None,
    now: float | None = None,
) -> bool:
    """Best-effort write of this worker's applied revision and heartbeat timestamp."""
    cache = get_cache_client()
    if not cache.enabled or cache.client is None:
        return False
    wid = worker_id or get_worker_id()
    ts = time.time() if now is None else float(now)
    payload = _encode_worker_entry(
        applied_revision=applied_revision,
        unapplied=unapplied,
        ts=ts,
    )
    try:
        await cache.client.hset(WORKER_APPLIED_HASH_KEY, wid, payload)
        await cache.client.expire(
            WORKER_APPLIED_HASH_KEY, int(WORKER_HEARTBEAT_TTL_SECONDS * 2)
        )
        return True
    except Exception as exc:  # noqa: BLE001 - never fail boot/refresh/GET on telemetry error
        logger.debug(
            "Failed to report worker applied deployment revision (%s)",
            type(exc).__name__,
        )
        return False


async def aggregate_worker_applied_state(
    *,
    local_applied_revision: int,
    local_unapplied: bool = False,
    worker_id: str | None = None,
    now: float | None = None,
    ttl_seconds: float = WORKER_HEARTBEAT_TTL_SECONDS,
) -> tuple[int, bool]:
    """Return ``(min_applied_revision, any_unapplied_or_unconfirmed)`` across all active workers.

    Always includes the responding worker's live local state. Whenever Redis is
    unavailable, times out, or aggregation fails, returns ``any_unapplied=True``
    so callers treat global sync as unconfirmed and keep the pending-apply
    indicator instead of substituting this worker's local state.
    """
    wid = worker_id or get_worker_id()
    ts_now = time.time() if now is None else float(now)
    active_revisions: list[int] = [int(local_applied_revision)]
    any_unapplied = bool(local_unapplied)

    cache = get_cache_client()
    if not cache.enabled or cache.client is None:
        return min(active_revisions), True

    payload = _encode_worker_entry(
        applied_revision=local_applied_revision,
        unapplied=local_unapplied,
        ts=ts_now,
    )
    try:
        await cache.client.hset(WORKER_APPLIED_HASH_KEY, wid, payload)
        await cache.client.expire(
            WORKER_APPLIED_HASH_KEY, max(60, int(ttl_seconds * 2))
        )
        raw_entries = await cache.client.hgetall(WORKER_APPLIED_HASH_KEY)
    except Exception as exc:  # noqa: BLE001 - treat aggregation failure as unconfirmed
        logger.debug(
            "Failed to aggregate worker applied deployment revisions (%s)",
            type(exc).__name__,
        )
        return min(active_revisions), True

    if not isinstance(raw_entries, dict):
        return min(active_revisions), True

    stale_fields: list[str] = []
    for raw_key, raw_val in raw_entries.items():
        entry_wid = _decode_str(raw_key)
        if entry_wid == wid:
            continue
        parsed = _parse_worker_entry(raw_val)
        if parsed is None:
            stale_fields.append(entry_wid)
            continue
        entry_rev, entry_unapplied, entry_ts = parsed
        if ts_now - entry_ts > ttl_seconds:
            stale_fields.append(entry_wid)
            continue
        active_revisions.append(entry_rev)
        if entry_unapplied:
            any_unapplied = True

    if stale_fields:
        try:
            await cache.client.hdel(WORKER_APPLIED_HASH_KEY, *stale_fields)
        except Exception:  # noqa: BLE001 - best-effort cleanup
            pass

    return min(active_revisions), any_unapplied
