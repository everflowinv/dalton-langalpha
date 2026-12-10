"""Dalton team member lookup (`dalton_user_roles ∪ dalton_roster_pending ∪ dalton_members`) and single-use invite signup."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
import re
import secrets
import threading
import time
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from typing import Any

from uuid import uuid4

import httpx
from fastapi import HTTPException, Request
from psycopg import errors as pg_errors
from psycopg.rows import dict_row
from psycopg.types.json import Json

from src.dalton.company_identity import COMPANY_SYSTEM_EMAIL
from src.dalton.database import members as members_db
from src.dalton.settings import (
    get_dalton_frontend_url,
    get_dalton_invite_email_domain,
    get_dalton_settings,
    get_dalton_trusted_proxies,
    get_supabase_secret_key,
    get_supabase_url,
    is_dalton_local_auth_enabled,
)
from src.server.database.pool import get_db_connection
from src.utils.cache.redis_cache import get_cache_client

logger = logging.getLogger(__name__)

INVITE_TTL_DAYS = 7
MAX_ACTIVE_INVITES_PER_USER = 20
MEMBER_CACHE_TTL_S = 60.0
INVITE_RATE_LIMIT_WINDOW_S = 60
DEFAULT_INVITE_RATE_LIMIT_PER_MINUTE = 20
ADMIN_USERS_PER_PAGE = 100
MAX_ADMIN_USER_PAGES = 1000

USERNAME_PATTERN = re.compile(r"^[a-z0-9._-]{3,32}$")
MIN_PASSWORD_LENGTH = 10
VALID_INVITE_TIERS: frozenset[str] = frozenset({"admin", "internal", "external"})
_DEFAULT_OTHER_PREFERENCE = {"auto_approve_handoffs": True}

INVITE_NOT_CONFIGURED_DETAIL = "邀请注册未配置"
INVITE_LIMIT_EXCEEDED_DETAIL = "你当前有效的邀请已达 20 个上限，请先撤销不用的邀请"
INVITE_SEALED_MEMBER_DETAIL = "该邮箱的成员已封存，请在成员页恢复"
INVITE_TRASHED_MEMBER_DETAIL = "该邮箱的成员在回收站中，请在成员页撤回删除"
INVITE_REMOVAL_IN_PROGRESS_DETAIL = "该邮箱的成员正在删除处理中，请稍后再试"

_STATUS_LABELS: dict[str, str] = {
    "pending": "待使用",
    "used": "已使用",
    "expired": "已过期",
    "revoked": "已撤销",
}

# Per-worker positive-only cache: maps lowercase email -> expires_at_monotonic.
# Negative results are NEVER cached, so when a user redeems an invite on Worker A
# and immediately logs in against Worker B, Worker B misses its positive cache and
# queries Postgres directly, seeing the new member immediately.
# A monotonic timestamp fence prevents an in-flight DB read started before an
# invalidation from backfilling stale positive entries after the invalidation.
_member_cache_lock = threading.RLock()
_positive_member_cache: dict[str, float] = {}
_member_cache_invalidated_at: float = 0.0


def invalidate_team_members_cache(
    *,
    now: float | None = None,
) -> None:
    """Clear the per-worker positive member email cache and advance its monotonic fence."""
    global _member_cache_invalidated_at
    ts = time.monotonic() if now is None else float(now)
    with _member_cache_lock:
        _positive_member_cache.clear()
        _member_cache_invalidated_at = max(_member_cache_invalidated_at, ts)


def reset_team_members_cache_for_test() -> None:
    """Reset the positive member email cache and monotonic fence (tests only)."""
    global _member_cache_invalidated_at
    with _member_cache_lock:
        _positive_member_cache.clear()
        _member_cache_invalidated_at = 0.0


def _store_positive_member_emails(
    emails: Iterable[str],
    *,
    read_started_at: float,
    cache: dict[str, float] | None = None,
    respect_fence: bool = True,
) -> bool:
    exp = read_started_at + MEMBER_CACHE_TTL_S
    if cache is not None and cache is not _positive_member_cache:
        for em in emails:
            if em:
                cache[em] = exp
        return True
    with _member_cache_lock:
        if respect_fence and read_started_at <= _member_cache_invalidated_at:
            return False
        for em in emails:
            if em:
                _positive_member_cache[em] = exp
        return True


def record_team_member_cached(
    email: str,
    *,
    cache: dict[str, float] | None = None,
    read_started_at: float | None = None,
) -> None:
    """Record a positive member email in the per-worker cache for `MEMBER_CACHE_TTL_S`."""
    normalized = str(email or "").strip().lower()
    if not normalized:
        return
    if read_started_at is not None:
        _store_positive_member_emails(
            (normalized,),
            read_started_at=float(read_started_at),
            cache=cache,
            respect_fence=True,
        )
        return
    _store_positive_member_emails(
        (normalized,),
        read_started_at=time.monotonic(),
        cache=cache,
        respect_fence=False,
    )


TEAM_ROSTER_UNAVAILABLE_DETAIL = "Team roster verification unavailable"


async def _fetch_db_member_emails_live(
    *,
    cache: dict[str, float] | None = None,
    conn: Any = None,
) -> set[str]:
    """Query `dalton_members` directly and populate positive cache entries for found emails.

    Raises HTTP 503 on database errors without populating cache.
    """
    read_started_at = time.monotonic()
    try:
        emails = (
            await members_db.list_member_emails(conn=conn)
            if conn is not None
            else await members_db.list_member_emails()
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Failed to query dalton_members emails (fail-closed 503): %s", type(exc).__name__)
        raise HTTPException(
            status_code=503, detail=TEAM_ROSTER_UNAVAILABLE_DETAIL
        ) from exc

    normalized_set: set[str] = set()
    for raw in emails:
        cleaned = str(raw or "").strip().lower()
        if cleaned:
            normalized_set.add(cleaned)
    if normalized_set and (conn is None or cache is not None):
        _store_positive_member_emails(
            normalized_set,
            read_started_at=read_started_at,
            cache=cache,
        )
    return normalized_set


async def _fetch_db_roster_emails_live(
    *,
    cache: dict[str, float] | None = None,
    conn: Any = None,
) -> set[str]:
    """Return ``dalton_user_roles (joined users.email) ∪ dalton_roster_pending ∪ dalton_members``.

    If any roster query fails, raises HTTP 503 without updating cache or classifying
    callers as non-members.
    """
    read_started_at = time.monotonic()
    try:
        raw_role_emails = (
            await members_db.list_local_role_member_emails(conn=conn)
            if conn is not None
            else await members_db.list_local_role_member_emails()
        )
        raw_pending_emails: set[str] = set()
        if not is_dalton_local_auth_enabled():
            raw_pending_emails = (
                await members_db.list_roster_pending_emails(conn=conn)
                if conn is not None
                else await members_db.list_roster_pending_emails()
            )
        raw_member_emails = (
            await members_db.list_member_emails(conn=conn)
            if conn is not None
            else await members_db.list_member_emails()
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(
            "Failed to query Dalton team roster emails from database (fail-closed 503): %s",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503, detail=TEAM_ROSTER_UNAVAILABLE_DETAIL
        ) from exc

    combined: set[str] = set()
    for raw in (*raw_role_emails, *raw_pending_emails, *raw_member_emails):
        cleaned = str(raw or "").strip().lower()
        if cleaned:
            combined.add(cleaned)
    if combined and not is_dalton_local_auth_enabled() and (conn is None or cache is not None):
        _store_positive_member_emails(
            combined,
            read_started_at=read_started_at,
            cache=cache,
        )
    return combined


async def get_team_member_emails(
    *,
    bypass_cache: bool = False,
    conn: Any = None,
) -> set[str]:
    """Return the unified DB team member email set (roles ∪ roster_pending ∪ dalton_members)."""
    return await _fetch_db_roster_emails_live(conn=conn)


async def is_team_member(
    email: str | None,
    *,
    user_id: str | None = None,
    bypass_cache: bool = False,
    cache: dict[str, float] | None = None,
    conn: Any = None,
) -> bool:
    """Return True if ``email`` is in ``dalton_user_roles``, ``dalton_roster_pending``, ``dalton_members``, or ``user_id`` is in ``dalton_pending_roles_by_uuid``.

    Only positive email memberships are cached (max 60s TTL, evicted on role-change broadcast).
    Cache misses, ``conn is not None``, and ``local`` auth mode always query PostgreSQL
    directly and never cache negative results.
    """
    normalized = str(email or "").strip().lower()
    uid = str(user_id or "").strip()
    if is_dalton_local_auth_enabled():
        if not normalized:
            return False
        emails = await _fetch_db_roster_emails_live(cache=cache, conn=conn)
        return normalized in emails

    if not normalized:
        return False

    target_cache = _positive_member_cache if cache is None else cache
    now = time.monotonic()
    if not bypass_cache and conn is None:
        if target_cache is _positive_member_cache:
            with _member_cache_lock:
                expires_at = _positive_member_cache.get(normalized)
                if expires_at is not None:
                    if now < expires_at:
                        return True
                    _positive_member_cache.pop(normalized, None)
        else:
            expires_at = target_cache.get(normalized)
            if expires_at is not None:
                if now < expires_at:
                    return True
                target_cache.pop(normalized, None)

    if uid:
        try:
            has_pending = (
                await members_db.has_pending_role_by_uuid(uid, conn=conn)
                if conn is not None
                else await members_db.has_pending_role_by_uuid(uid)
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning(
                "Failed to query dalton_pending_roles_by_uuid (fail-closed 503): %s",
                type(exc).__name__,
            )
            raise HTTPException(
                status_code=503, detail=TEAM_ROSTER_UNAVAILABLE_DETAIL
            ) from exc
        if has_pending:
            return True

    db_emails = await _fetch_db_roster_emails_live(cache=target_cache, conn=conn)
    return normalized in db_emails


def is_invite_pm(user_id: str | None) -> bool:
    """Return True if ``user_id`` is an administrator in ``dalton_user_roles``."""
    uid = str(user_id or "").strip()
    if not uid:
        return False
    from src.dalton.access_tiers import is_admin_user_sync

    return is_admin_user_sync(uid)


async def get_user_tier(user_id: str | None, *, conn: Any = None) -> str:
    """Return the caller's access tier (`admin`, `internal`, or `external`)."""
    from src.dalton.access_tiers import get_user_tier as _get_user_tier

    return (
        await _get_user_tier(user_id, conn=conn)
        if conn is not None
        else await _get_user_tier(user_id)
    )


async def require_pm_for_invites(user_id: str | None) -> tuple[str, str]:
    """Verify caller is an authenticated internal member (`admin` or `internal`)."""
    from src.dalton.auth_guards import (
        raise_external_member_forbidden,
        raise_invites_disabled_in_oss,
    )
    from src.dalton.settings import is_dalton_single_user_oss_mode

    uid = str(user_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")
    if is_dalton_single_user_oss_mode():
        raise_invites_disabled_in_oss("单人模式下无需使用团队邀请")
    tier = await get_user_tier(uid)
    if tier not in ("admin", "internal"):
        raise_external_member_forbidden("仅内部成员可管理邀请链接")
    return uid, tier


def _require_invite_supabase_config() -> tuple[str, str]:
    """Return `(supabase_url, supabase_secret_key)` or raise HTTP 503 `邀请注册未配置`."""
    supabase_url = get_supabase_url()
    secret_key = get_supabase_secret_key()
    if not supabase_url or not secret_key:
        raise HTTPException(status_code=503, detail=INVITE_NOT_CONFIGURED_DETAIL)
    return supabase_url, secret_key


def hash_invite_token(token: str) -> str:
    """Return lowercase SHA-256 hex digest of a raw invite token."""
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def _verify_token_digest(row: dict[str, Any] | None, expected_sha256: str) -> bool:
    """Constant-time verification of `row['token_sha256']` against `expected_sha256`."""
    if not row:
        return False
    stored = str(row.get("token_sha256") or "").strip().lower()
    expected = str(expected_sha256 or "").strip().lower()
    if not stored or not expected:
        return False
    return hmac.compare_digest(stored, expected)


def _resolve_invite_frontend_base_url() -> str:
    """Return the frontend base URL used to build `{DALTON_FRONTEND_URL}/invite#{token}`."""
    url = get_dalton_frontend_url()
    if url:
        return url.rstrip("/")
    for key in ("DALTON_FRONTEND_URL", "PUBLIC_APP_URL", "FRONTEND_URL"):
        val = os.getenv(key, "").strip().rstrip("/")
        if val:
            return val
    return "http://localhost:5173"


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: Any) -> str | None:
    if dt is None:
        return None
    if isinstance(dt, datetime):
        return _ensure_utc(dt).isoformat()  # type: ignore[union-attr]
    return str(dt)


def compute_invite_status(
    row: dict[str, Any],
    *,
    now: datetime | None = None,
) -> tuple[str, str]:
    """Compute `(status_code, status_label_zh)` for an invite row."""
    ref_now = _ensure_utc(now) or datetime.now(timezone.utc)
    if row.get("used_at") is not None:
        return "used", _STATUS_LABELS["used"]
    if row.get("revoked_at") is not None:
        return "revoked", _STATUS_LABELS["revoked"]
    expires_at = _ensure_utc(row.get("expires_at"))
    if expires_at is not None and expires_at <= ref_now:
        return "expired", _STATUS_LABELS["expired"]
    return "pending", _STATUS_LABELS["pending"]


def _format_invite_summary(
    row: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    status, status_label = compute_invite_status(row, now=now)
    used_by_username = row.get("used_by_username")
    if not used_by_username and row.get("used_by_email"):
        used_email = str(row["used_by_email"]).strip()
        used_by_username = used_email.split("@", 1)[0] if "@" in used_email else used_email
    summary: dict[str, Any] = {
        "invite_id": str(row.get("invite_id") or ""),
        "status": status,
        "status_label": status_label,
        "created_at": _iso(row.get("created_at")),
        "expires_at": _iso(row.get("expires_at")),
        "used_at": _iso(row.get("used_at")),
        "revoked_at": _iso(row.get("revoked_at")),
        "used_by_username": used_by_username,
        "username": used_by_username,
    }
    summary["tier"] = str(row.get("tier") or "external").strip().lower() or "external"
    return summary


def validate_invite_credentials(username: str, password: str) -> tuple[str, str]:
    """Validate `username` and `password` rules and return `(username, email)`."""
    raw_username = str(username if username is not None else "")
    if not raw_username or not USERNAME_PATTERN.fullmatch(raw_username):
        raise HTTPException(
            status_code=400,
            detail="用户名须为 3–32 位小写字母、数字或 ._-",
        )
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=400,
            detail="密码至少需要 10 位",
        )
    domain = get_dalton_invite_email_domain()
    email = f"{raw_username}@{domain}".lower()
    return raw_username, email


def _unwrap_ipv4_mapped(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Convert IPv4-mapped IPv6 addresses (`::ffff:a.b.c.d`) to `IPv4Address`."""
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _is_trusted_proxy_ip(ip_str: str, trusted_specs: tuple[str, ...]) -> bool:
    """Return True if `ip_str` matches any IP or CIDR in `trusted_specs`."""
    cleaned = str(ip_str or "").strip()
    if not cleaned:
        return False
    try:
        addr = _unwrap_ipv4_mapped(ipaddress.ip_address(cleaned))
    except ValueError:
        return cleaned in trusted_specs

    for spec in trusted_specs:
        s = spec.strip()
        if not s:
            continue
        try:
            if "/" in s:
                net = ipaddress.ip_network(s, strict=False)
                if addr in net:
                    return True
            else:
                if addr == _unwrap_ipv4_mapped(ipaddress.ip_address(s)):
                    return True
        except ValueError:
            if cleaned == s:
                return True
    return False


def _extract_client_ip(request: Request | None) -> str:
    """Resolve client IP from `request.client.host`, trusting `X-Forwarded-For` only from `DALTON_TRUSTED_PROXIES`."""
    if request is None:
        return "local"
    client = getattr(request, "client", None)
    peer_host = str(getattr(client, "host", "") or "").strip() if client is not None else ""
    if not peer_host:
        peer_host = "unknown"

    trusted_proxies = get_dalton_trusted_proxies()
    if not _is_trusted_proxy_ip(peer_host, trusted_proxies):
        return peer_host

    headers = getattr(request, "headers", None)
    xff = headers.get("x-forwarded-for") if headers else None
    if not xff:
        return peer_host

    chain = [part.strip() for part in str(xff).split(",") if part.strip()]
    if not chain:
        return peer_host

    # Walk right-to-left and pick the first address that is NOT a trusted proxy.
    for candidate in reversed(chain):
        if not _is_trusted_proxy_ip(candidate, trusted_proxies):
            return candidate
    return chain[0]


def _get_rate_limit_per_minute() -> int:
    raw = os.getenv("DALTON_INVITE_RATE_LIMIT_PER_MINUTE", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return DEFAULT_INVITE_RATE_LIMIT_PER_MINUTE


async def enforce_invite_rate_limit(
    request: Request | None,
    *,
    action: str = "invite",
) -> None:
    """Enforce per-IP per-minute rate limit via Redis (`INCR` + `EXPIRE`).

    Fails closed with HTTP 503 when Redis is disabled or unreachable.
    """
    ip = _extract_client_ip(request)
    limit = _get_rate_limit_per_minute()
    bucket = int(time.time() // INVITE_RATE_LIMIT_WINDOW_S)
    redis_key = f"dalton:invite:ratelimit:{action}:{ip}:{bucket}"

    try:
        cache = get_cache_client()
    except Exception as exc:
        logger.error("Failed to obtain Redis cache client for invite rate limit: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="限流服务不可用，请稍后重试") from exc

    if cache is None or not getattr(cache, "enabled", False) or getattr(cache, "client", None) is None:
        raise HTTPException(status_code=503, detail="限流服务不可用，请稍后重试")

    try:
        count = int(await cache.client.incr(redis_key))
        if count == 1:
            await cache.client.expire(redis_key, INVITE_RATE_LIMIT_WINDOW_S)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Redis invite rate limit failed: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="限流服务不可用，请稍后重试") from exc

    if count > limit:
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")


async def create_invite_for_pm(
    user_id: str | None,
    *,
    tier: str | None = None,
) -> dict[str, Any]:
    """Create a 7-day single-use invite token for internal members (`admin` or `internal`).

    Administrators may specify ``tier`` in ``('external', 'internal', 'admin')``
    (default ``'external'``) in both ``local`` and ``supabase`` auth modes; internal
    members may only issue ``'external'`` invites (capped at 20 active invites under
    an advisory lock). In ``supabase`` mode, requires Supabase Admin config.
    Link uses URL fragment (`{DALTON_FRONTEND_URL}/invite#{token}`) so the token
    is never sent in HTTP request paths or server access logs.
    """
    uid, caller_tier = await require_pm_for_invites(user_id)
    local_mode = is_dalton_local_auth_enabled()
    target_tier = str(tier if tier is not None else "external").strip().lower() or "external"
    if target_tier not in VALID_INVITE_TIERS:
        raise HTTPException(
            status_code=400,
            detail="邀请等级仅支持 external、internal 或 admin",
        )
    if target_tier != "external" and caller_tier != "admin":
        from src.dalton.auth_guards import raise_admin_required

        raise_admin_required("仅管理员可创建内部成员或管理员邀请链接")
    if not local_mode:
        _require_invite_supabase_config()

    token = secrets.token_urlsafe(32)
    token_sha256 = hash_invite_token(token)
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(days=INVITE_TTL_DAYS)

    insert_kwargs: dict[str, Any] = {
        "token_sha256": token_sha256,
        "created_by_user_id": uid,
        "expires_at": expires_at,
        "tier": target_tier,
    }

    if caller_tier == "admin":
        row = await members_db.insert_invite(**insert_kwargs)
    else:
        async with get_db_connection() as conn:
            async with conn.transaction():
                await members_db.lock_invite_creator(uid, conn=conn)
                active_count = await members_db.count_active_invites_by_creator(
                    uid, conn=conn
                )
                if active_count >= MAX_ACTIVE_INVITES_PER_USER:
                    raise HTTPException(
                        status_code=409,
                        detail=INVITE_LIMIT_EXCEEDED_DETAIL,
                    )
                row = await members_db.insert_invite(
                    **insert_kwargs,
                    conn=conn,
                )
    frontend_base = _resolve_invite_frontend_base_url()
    invite_url = f"{frontend_base}/invite#{token}"
    summary = _format_invite_summary(row, now=now)
    return {
        **summary,
        "token": token,
        "url": invite_url,
        "invite_url": invite_url,
    }


async def list_invites_for_pm(user_id: str | None) -> list[dict[str, Any]]:
    """Return invites for management view without exposing token or token hash.

    Internal members see only their own invites (`created_by_user_id == uid` filtered in SQL);
    admins see all invites.
    """
    uid, tier = await require_pm_for_invites(user_id)
    if tier == "admin":
        rows = await members_db.list_invites()
    else:
        rows = await members_db.list_invites(created_by_user_id=uid)
    now = datetime.now(timezone.utc)
    return [_format_invite_summary(r, now=now) for r in rows]


async def revoke_invite_for_pm(user_id: str | None, invite_id: str) -> dict[str, Any]:
    """Revoke an unused invite (`admin` can revoke any; `internal` only their own via single UPDATE)."""
    uid, tier = await require_pm_for_invites(user_id)
    if tier == "admin":
        existing = await members_db.get_invite_by_id(invite_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="邀请不存在")
        if existing.get("used_at") is not None:
            raise HTTPException(status_code=409, detail="邀请已被使用，无法撤销")

        updated = await members_db.revoke_invite(invite_id)
        if updated is None:
            raise HTTPException(status_code=409, detail="邀请已被使用，无法撤销")
        return _format_invite_summary(updated)

    updated = await members_db.revoke_invite(invite_id, created_by_user_id=uid)
    if updated is None:
        raise HTTPException(status_code=404, detail="邀请不存在")
    return _format_invite_summary(updated)


async def check_invite_token(token: str) -> dict[str, Any]:
    """Public check returning ONLY `valid: bool` and `reason: str | None`."""
    cleaned = str(token or "").strip()
    if not cleaned:
        return {"valid": False, "reason": "not_found"}

    token_sha256 = hash_invite_token(cleaned)
    row = await members_db.get_invite_by_token_hash(token_sha256)
    if not _verify_token_digest(row, token_sha256):
        return {"valid": False, "reason": "not_found"}

    status, _ = compute_invite_status(row)  # type: ignore[arg-type]
    if status != "pending":
        return {"valid": False, "reason": status}

    return {"valid": True, "reason": None}


def _response_indicates_existing_user(resp: httpx.Response) -> bool:
    """Return True if a Supabase Admin create-user response indicates the email already exists."""
    if resp.status_code not in (400, 409, 422):
        return False
    try:
        data = resp.json()
    except Exception:
        data = None
    if isinstance(data, dict):
        code = str(data.get("error_code") or data.get("code") or "").lower()
        msg = " ".join(
            str(data.get(k) or "")
            for k in ("msg", "message", "error_description", "error")
        ).lower()
        if "exists" in code or "already" in code:
            return True
        if any(tok in msg for tok in ("already", "exists", "registered", "duplicate")):
            return True
    text = (resp.text or "").lower()
    return any(tok in text for tok in ("already", "exists", "registered", "duplicate"))


async def _find_existing_supabase_user_by_email(
    *,
    client: httpx.AsyncClient,
    admin_users_url: str,
    headers: dict[str, str],
    email: str,
) -> dict[str, Any] | None:
    """Paginate `GET /auth/v1/admin/users` until the user matching `email` is found or a page returns fewer than `ADMIN_USERS_PER_PAGE` users."""
    target = email.strip().lower()
    for page in range(1, MAX_ADMIN_USER_PAGES + 1):
        sep = "&" if "?" in admin_users_url else "?"
        page_url = f"{admin_users_url}{sep}page={page}&per_page={ADMIN_USERS_PER_PAGE}"
        resp = await client.get(page_url, headers=headers)
        if resp.status_code != 200:
            return None
        try:
            payload = resp.json()
        except Exception:
            return None

        users: list[Any]
        if isinstance(payload, dict) and isinstance(payload.get("users"), list):
            users = payload["users"]
        elif isinstance(payload, list):
            users = payload
        elif isinstance(payload, dict) and payload.get("email"):
            users = [payload]
        else:
            users = []

        if not users:
            return None

        for user in users:
            if isinstance(user, dict) and str(user.get("email") or "").strip().lower() == target:
                return user

        if len(users) < ADMIN_USERS_PER_PAGE:
            return None

    logger.error(
        "Supabase Admin API user lookup exceeded safety limit (%s pages) for email=%s",
        MAX_ADMIN_USER_PAGES,
        target,
    )
    raise HTTPException(status_code=502, detail="创建账户失败，请稍后重试")


async def _update_supabase_user_password(
    *,
    client: httpx.AsyncClient,
    admin_users_url: str,
    headers: dict[str, str],
    supabase_user_id: str,
    password: str,
) -> dict[str, Any]:
    """Update an existing Supabase user's password via `PUT /auth/v1/admin/users/{id}`."""
    user_url = f"{admin_users_url.rstrip('/')}/{supabase_user_id}"
    resp = await client.put(
        user_url,
        json={"password": password, "email_confirm": True},
        headers=headers,
    )
    if resp.status_code not in (200, 201):
        logger.error(
            "Supabase Admin API failed to update password for user_id=%s (status=%s)",
            supabase_user_id,
            resp.status_code,
        )
        raise HTTPException(status_code=502, detail="创建账户失败，请稍后重试")
    try:
        data = resp.json()
    except Exception:
        data = {}
    return data if isinstance(data, dict) else {"id": supabase_user_id}


async def ensure_supabase_invite_user(
    *,
    supabase_url: str,
    secret_key: str,
    email: str,
    password: str,
    invite_id: str,
    allow_existing_retry: bool = False,
) -> dict[str, Any]:
    """Create user via Supabase Admin API, or recover & update password on bound invite retry.

    - Writes `app_metadata: {"dalton_invite_id": invite_id}` on creation so only
      accounts created by this invite carry its ownership tag.
    - If the email already exists in Supabase, only recovers and updates the
      password when `allow_existing_retry` is True AND the existing user's
      `app_metadata.dalton_invite_id == invite_id`; otherwise raises HTTP 409
      `用户名已被占用` without modifying the account.
    - Never logs `secret_key`.
    """
    admin_users_url = f"{supabase_url.rstrip('/')}/auth/v1/admin/users"
    headers = {
        "apikey": secret_key,
        "Authorization": f"Bearer {secret_key}",
        "Content-Type": "application/json",
    }
    body = {
        "email": email,
        "password": password,
        "email_confirm": True,
        "app_metadata": {"dalton_invite_id": invite_id},
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(admin_users_url, json=body, headers=headers)
            if resp.status_code in (200, 201):
                try:
                    data = resp.json()
                except Exception:
                    data = {}
                return data if isinstance(data, dict) else {"email": email}

            if _response_indicates_existing_user(resp):
                if not allow_existing_retry:
                    raise HTTPException(status_code=409, detail="用户名已被占用")

                existing = await _find_existing_supabase_user_by_email(
                    client=client,
                    admin_users_url=admin_users_url,
                    headers=headers,
                    email=email,
                )
                if existing is not None:
                    app_metadata = existing.get("app_metadata")
                    existing_invite_id = (
                        str(app_metadata.get("dalton_invite_id") or "").strip()
                        if isinstance(app_metadata, dict)
                        else ""
                    )
                    if not invite_id or existing_invite_id != invite_id:
                        raise HTTPException(status_code=409, detail="用户名已被占用")

                    existing_id = str(existing.get("id") or "").strip()
                    if not existing_id:
                        raise HTTPException(status_code=502, detail="创建账户失败，请稍后重试")
                    await _update_supabase_user_password(
                        client=client,
                        admin_users_url=admin_users_url,
                        headers=headers,
                        supabase_user_id=existing_id,
                        password=password,
                    )
                    return existing
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Supabase Admin API request failed for email=%s: %s",
            email,
            type(exc).__name__,
        )
        raise HTTPException(status_code=502, detail="创建账户失败，请稍后重试") from exc

    logger.error(
        "Supabase Admin API rejected user creation for email=%s (status=%s)",
        email,
        resp.status_code,
    )
    raise HTTPException(status_code=502, detail="创建账户失败，请稍后重试")


async def _require_invite_creator_not_removed(
    invite: dict[str, Any],
    *,
    conn: Any = None,
) -> None:
    """Reject invite redemption if the invite's creator is in an active blocking removal phase."""
    creator_uid = str(invite.get("created_by_user_id") or "").strip()
    if not creator_uid:
        return
    from src.dalton.services.member_removal_state import is_user_access_revoked

    try:
        revoked = (
            await is_user_access_revoked(creator_uid, conn=conn, bypass_cache=True)
            if conn is not None
            else await is_user_access_revoked(creator_uid, bypass_cache=True)
        )
    except Exception as exc:
        logger.warning(
            "Failed to verify invite creator removal status creator=%s (fail-closed 503): %s",
            creator_uid,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail="服务暂时不可用，请稍后重试",
        ) from exc
    if revoked:
        raise HTTPException(status_code=400, detail="邀请链接无效或已过期")


async def _require_invite_email_not_removed(
    email: str | None,
    *,
    conn: Any = None,
) -> None:
    """Reject invite redemption if ``email`` hits an active removal ledger row."""
    norm_email = str(email or "").strip().lower()
    if not norm_email:
        return
    from src.dalton.database import member_removals as member_removals_db

    try:
        phase = (
            await member_removals_db.get_active_removal_phase_by_email(
                norm_email, conn=conn
            )
            if conn is not None
            else await member_removals_db.get_active_removal_phase_by_email(norm_email)
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(
            "Failed to verify invite email removal status email=%s (fail-closed 503): %s",
            norm_email,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail="服务暂时不可用，请稍后重试",
        ) from exc
    if phase == "sealed":
        raise HTTPException(status_code=409, detail=INVITE_SEALED_MEMBER_DETAIL)
    if phase == "trashed":
        raise HTTPException(status_code=409, detail=INVITE_TRASHED_MEMBER_DETAIL)
    if phase is not None:
        raise HTTPException(status_code=409, detail=INVITE_REMOVAL_IN_PROGRESS_DETAIL)


async def _redeem_invite_token_local(
    *,
    token: str,
    username: str,
    password: str,
) -> dict[str, Any]:
    """Single-transaction local-account invite redemption for ``DALTON_AUTH_MODE=local``.

    1. Validates username/password policy and pre-checks invite validity before scheduling
       off-loop scrypt hashing so invalid tokens never burn CPU/memory.
    2. Hashes the password off the event loop via ``hash_password_async``.
    3. Inside a single PostgreSQL transaction, locks the invite row (``FOR UPDATE``),
       constant-time verifies ``token_sha256``, verifies pending status against DB
       ``clock_timestamp()``, checks username/email uniqueness, creates ``users``,
       ``user_preferences``, ``dalton_local_credentials``, ``dalton_user_roles`` (with
       the invite's persisted ``tier``), and ``dalton_members``, and marks the invite used.
    """
    from src.dalton.auth.passwords import hash_password_async, validate_password_policy

    cleaned_token = str(token or "").strip()
    if not cleaned_token:
        raise HTTPException(status_code=400, detail="邀请链接无效或已过期")

    normalized_username, email = validate_invite_credentials(username, password)
    if email == COMPANY_SYSTEM_EMAIL:
        raise HTTPException(status_code=400, detail="该用户名不可用")
    try:
        validate_password_policy(password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    token_sha256 = hash_invite_token(cleaned_token)

    # Pre-check invite validity before running off-loop scrypt hashing.
    precheck = await members_db.get_invite_by_token_hash(token_sha256)
    if not _verify_token_digest(precheck, token_sha256):
        raise HTTPException(status_code=400, detail="邀请链接无效或已过期")
    assert precheck is not None
    pre_status, _ = compute_invite_status(precheck)
    if pre_status != "pending":
        raise HTTPException(status_code=400, detail="邀请链接无效或已过期")
    await _require_invite_creator_not_removed(precheck)
    await _require_invite_email_not_removed(email)

    password_hash = await hash_password_async(password)
    default_tz = str(get_dalton_settings().timezone)
    user_id = str(uuid4())

    try:
        async with get_db_connection() as conn:
            async with conn.transaction():
                invite = await members_db.lock_invite_by_token_hash(token_sha256, conn=conn)
                if not _verify_token_digest(invite, token_sha256):
                    raise HTTPException(status_code=400, detail="邀请链接无效或已过期")
                assert invite is not None

                async with conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute("SELECT clock_timestamp() AS db_now")
                    clock_row = await cur.fetchone()
                    db_now = (
                        _ensure_utc(clock_row["db_now"])
                        if clock_row and clock_row.get("db_now") is not None
                        else datetime.now(timezone.utc)
                    )
                    assert db_now is not None

                    status, _ = compute_invite_status(invite, now=db_now)
                    if status != "pending":
                        raise HTTPException(status_code=400, detail="邀请链接无效或已过期")
                    await _require_invite_creator_not_removed(invite, conn=conn)
                    await _require_invite_email_not_removed(email, conn=conn)

                    await cur.execute(
                        "SELECT 1 FROM dalton_local_credentials WHERE email = %s OR username = %s LIMIT 1",
                        (email, normalized_username),
                    )
                    if await cur.fetchone() is not None:
                        raise HTTPException(status_code=409, detail="用户名已被占用")

                    await cur.execute(
                        "SELECT 1 FROM users WHERE LOWER(email) = %s LIMIT 1",
                        (email,),
                    )
                    if await cur.fetchone() is not None:
                        raise HTTPException(status_code=409, detail="用户名已被占用")

                    existing_by_username = await members_db.get_member_by_username(
                        normalized_username, conn=conn
                    )
                    if existing_by_username is not None:
                        raise HTTPException(status_code=409, detail="用户名已被占用")

                    existing_by_email = await members_db.get_member_by_email(
                        email, conn=conn
                    )
                    if existing_by_email is not None:
                        raise HTTPException(status_code=409, detail="用户名已被占用")

                    invite_id = str(invite["invite_id"])
                    invited_by_user_id = str(invite.get("created_by_user_id") or "").strip() or None
                    raw_tier = str(invite.get("tier") or "external").strip().lower()
                    invite_tier = raw_tier if raw_tier in VALID_INVITE_TIERS else "external"

                    # 1. users
                    await cur.execute(
                        """
                        INSERT INTO users (
                            user_id, email, name, auth_provider, timezone,
                            onboarding_completed, created_at, updated_at
                        )
                        VALUES (%s, %s, %s, 'local', %s, FALSE, %s, %s)
                        """,
                        (user_id, email, normalized_username, default_tz, db_now, db_now),
                    )
                    # 2. user_preferences
                    await cur.execute(
                        """
                        INSERT INTO user_preferences (
                            user_preference_id, user_id, other_preference,
                            created_at, updated_at
                        )
                        VALUES (gen_random_uuid(), %s, %s::jsonb, %s, %s)
                        ON CONFLICT (user_id) DO NOTHING
                        """,
                        (user_id, Json(_DEFAULT_OTHER_PREFERENCE), db_now, db_now),
                    )
                    # 3. dalton_local_credentials
                    await cur.execute(
                        """
                        INSERT INTO dalton_local_credentials (
                            user_id, email, username, password_hash,
                            password_changed_at, failed_attempts, locked_until,
                            created_at, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, 0, NULL, %s, %s)
                        """,
                        (
                            user_id,
                            email,
                            normalized_username,
                            password_hash,
                            db_now,
                            db_now,
                            db_now,
                        ),
                    )
                    # 4. dalton_user_roles
                    await cur.execute(
                        """
                        INSERT INTO dalton_user_roles (
                            user_id, tier, granted_by, created_at, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s)
                        """,
                        (
                            user_id,
                            invite_tier,
                            invited_by_user_id or "invite",
                            db_now,
                            db_now,
                        ),
                    )
                    # 5. dalton_members (keeps username index & audit record)
                    await members_db.insert_member(
                        email=email,
                        username=normalized_username,
                        source="invite",
                        invited_by_user_id=invited_by_user_id,
                        conn=conn,
                    )
                    # 6. Mark invite used (enforces single-use atomically inside the transaction)
                    marked = await members_db.mark_invite_used(
                        invite_id=invite_id,
                        used_by_email=email,
                        supabase_user_id=None,
                        conn=conn,
                    )
                    if marked is None:
                        raise HTTPException(status_code=400, detail="邀请链接无效或已过期")
    except pg_errors.UniqueViolation as exc:
        raise HTTPException(status_code=409, detail="用户名已被占用") from exc

    record_team_member_cached(email)
    return {
        "ok": True,
        "user_id": user_id,
        "username": normalized_username,
        "email": email,
        "tier": invite_tier,
    }


async def redeem_invite_token(
    *,
    token: str,
    username: str,
    password: str,
) -> dict[str, Any]:
    """Redeem a single-use invite token (local single-transaction in ``local`` mode, Supabase two-phase otherwise)."""
    from src.dalton.auth_guards import raise_invites_disabled_in_oss
    from src.dalton.settings import is_dalton_single_user_oss_mode

    if is_dalton_single_user_oss_mode():
        raise_invites_disabled_in_oss("单人模式下无需使用团队邀请")
    if is_dalton_local_auth_enabled():
        return await _redeem_invite_token_local(
            token=token,
            username=username,
            password=password,
        )
    cleaned_token = str(token or "").strip()
    if not cleaned_token:
        raise HTTPException(status_code=400, detail="邀请链接无效或已过期")

    normalized_username, email = validate_invite_credentials(username, password)
    supabase_url, secret_key = _require_invite_supabase_config()
    token_sha256 = hash_invite_token(cleaned_token)

    # Phase 1: Lock invite, verify state & conflicts, record `redeeming_username` + `redeeming_at`
    async with get_db_connection() as conn:
        async with conn.transaction():
            invite = await members_db.lock_invite_by_token_hash(token_sha256, conn=conn)
            if not _verify_token_digest(invite, token_sha256):
                raise HTTPException(status_code=400, detail="邀请链接无效或已过期")
            assert invite is not None

            status, _ = compute_invite_status(invite)
            if status != "pending":
                raise HTTPException(status_code=400, detail="邀请链接无效或已过期")
            await _require_invite_creator_not_removed(invite, conn=conn)
            await _require_invite_email_not_removed(email, conn=conn)

            prior_redeeming_username = (
                str(invite.get("redeeming_username") or "").strip().lower() or None
            )
            is_retry = prior_redeeming_username is not None
            if is_retry and prior_redeeming_username != normalized_username:
                raise HTTPException(status_code=409, detail="用户名已被占用")

            existing_by_username = await members_db.get_member_by_username(
                normalized_username,
                conn=conn,
            )
            if existing_by_username is not None:
                raise HTTPException(status_code=409, detail="用户名已被占用")

            existing_by_email = await members_db.get_member_by_email(
                email,
                conn=conn,
            )
            existing_roster_emails = (
                set()
                if existing_by_email is not None
                else (
                    (await members_db.list_roster_pending_emails(conn=conn))
                    | (await members_db.list_local_role_member_emails(conn=conn))
                )
            )
            if existing_by_email is not None or email in existing_roster_emails:
                raise HTTPException(status_code=409, detail="用户名已被占用")

            invite_id = str(invite["invite_id"])
            invited_by_user_id = str(invite.get("created_by_user_id") or "") or None
            claimed = await members_db.mark_invite_redeeming(
                invite_id=invite_id,
                redeeming_username=normalized_username,
                conn=conn,
            )
            if claimed is None:
                raise HTTPException(status_code=400, detail="邀请链接无效或已过期")

    # Phase 2: Create or recover user in Supabase Admin API
    try:
        supabase_user = await ensure_supabase_invite_user(
            supabase_url=supabase_url,
            secret_key=secret_key,
            email=email,
            password=password,
            invite_id=invite_id,
            allow_existing_retry=is_retry,
        )
    except HTTPException as exc:
        if exc.status_code == 409:
            try:
                await members_db.clear_invite_redeeming(
                    invite_id=invite_id,
                    redeeming_username=normalized_username,
                )
            except Exception as clear_exc:
                logger.warning(
                    "Failed to clear redeeming state for invite_id=%s username=%s: %s",
                    invite_id,
                    normalized_username,
                    type(clear_exc).__name__,
                )
        raise

    supabase_user_id = str((supabase_user or {}).get("id") or "").strip() or None

    # Phase 3: Persist member row and mark invite used with `supabase_user_id`
    async with get_db_connection() as conn:
        async with conn.transaction():
            locked_invite = await members_db.lock_invite_by_token_hash(token_sha256, conn=conn)
            if not _verify_token_digest(locked_invite, token_sha256):
                raise HTTPException(status_code=400, detail="邀请链接无效或已过期")
            assert locked_invite is not None

            status, _ = compute_invite_status(locked_invite)
            if status != "pending":
                raise HTTPException(status_code=400, detail="邀请链接无效或已过期")
            await _require_invite_creator_not_removed(locked_invite, conn=conn)
            await _require_invite_email_not_removed(email, conn=conn)

            locked_redeeming = (
                str(locked_invite.get("redeeming_username") or "").strip().lower() or None
            )
            if locked_redeeming != normalized_username:
                raise HTTPException(status_code=409, detail="用户名已被占用")

            await members_db.insert_member(
                email=email,
                username=normalized_username,
                source="invite",
                invited_by_user_id=invited_by_user_id,
                conn=conn,
            )
            marked = await members_db.mark_invite_used(
                invite_id=invite_id,
                used_by_email=email,
                supabase_user_id=supabase_user_id,
                conn=conn,
            )
            if marked is None:
                raise HTTPException(status_code=400, detail="邀请链接无效或已过期")
            raw_tier = str(locked_invite.get("tier") or "external").strip().lower()
            invite_tier = raw_tier if raw_tier in VALID_INVITE_TIERS else "external"
            if supabase_user_id:
                from src.dalton.auth.roles import record_pending_invite_role

                await record_pending_invite_role(
                    user_id=supabase_user_id,
                    tier=invite_tier,  # type: ignore[arg-type]
                    granted_by=invited_by_user_id or "invite",
                    conn=conn,
                )

    record_team_member_cached(email)
    return {
        "ok": True,
        "username": normalized_username,
        "email": email,
        "supabase_user_id": supabase_user_id,
    }
