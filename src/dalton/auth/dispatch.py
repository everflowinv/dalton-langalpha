"""Unified backend authentication dispatch for ``HOST_MODE == "oss"``.

Eliminates the passwordless ``local-dev-user`` bypass when ``DALTON_AUTH_MODE`` is
``local`` (or an unknown/invalid value):
- ``DALTON_AUTH_MODE == "oss"`` (explicitly): returns ``local_dev_user_id``.
- ``DALTON_AUTH_MODE == "local"``: strictly verifies local HS256 JWT tokens AND verifies
  that the ``sid`` session in ``dalton_local_sessions`` is active and unrevoked.
- ``DALTON_AUTH_MODE == "supabase"``: handled by the existing Supabase path upstream
  (kept untouched); if reached here unexpectedly, fails closed with HTTP 503.
- Any other value: fails closed with HTTP 503 (or WS 1008).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, WebSocket, WebSocketException, status
from fastapi.security import HTTPAuthorizationCredentials

from src.dalton.auth.sessions import verify_local_session_active
from src.dalton.auth.tokens import (
    WS_TICKET_TTL_SECONDS,
    LocalAccessClaims,
    decode_local_access_token,
    verify_local_ws_ticket,
)
from src.dalton.company_identity import (
    is_company_system_user,
    reject_company_system_auth,
)
from src.dalton.services.member_removal_state import (
    get_invalidation_epoch,
    is_user_access_revoked,
    note_member_removal_checked,
    register_revocation_wake_event,
    unregister_revocation_wake_event,
)
from src.dalton.settings import (
    get_dalton_auth_mode,
    is_dalton_local_auth_enabled,
    is_dalton_supabase_auth_enabled,
)

logger = logging.getLogger(__name__)

MAX_SESSION_RECHECK_SECONDS = 30.0
DEFAULT_WS_SESSION_RECHECK_SECONDS = 30.0
DEFAULT_SSE_SESSION_RECHECK_SECONDS = 30.0
WS_TICKET_JTI_REDIS_PREFIX = "dalton:local:ws_ticket:jti:"

# Dedicated Redis client/pool for one-time WS ticket replay protection,
# completely independent of the optional `REDIS_CACHE_ENABLED` cache toggle.
_ws_ticket_redis_client: Any = None
_ws_ticket_redis_pool: Any = None
_ws_ticket_redis_key: tuple[str, int] | None = None


def _resolve_ws_ticket_redis_url() -> str:
    """Resolve the Redis URL for WS ticket replay checks (ignores REDIS_CACHE_ENABLED)."""
    from src.config.settings import get_nested_config

    return (
        get_nested_config("redis.url")
        or os.getenv("REDIS_URL", "redis://localhost:6379/0")
    )


async def _get_ws_ticket_redis_client() -> Any:
    """Return a Redis client for WS ticket replay protection, independent of ``REDIS_CACHE_ENABLED``."""
    global _ws_ticket_redis_client, _ws_ticket_redis_pool, _ws_ticket_redis_key

    url = _resolve_ws_ticket_redis_url()
    loop_id = id(asyncio.get_running_loop())
    key = (url, loop_id)
    if _ws_ticket_redis_client is not None and _ws_ticket_redis_key == key:
        return _ws_ticket_redis_client

    import redis.asyncio as async_redis
    from redis.asyncio.connection import BlockingConnectionPool

    from src.config.settings import (
        get_redis_max_connections,
        get_redis_pool_timeout,
        get_redis_socket_connect_timeout,
        get_redis_socket_timeout,
    )

    try:
        pool = BlockingConnectionPool.from_url(
            url,
            max_connections=max(4, min(16, get_redis_max_connections())),
            timeout=get_redis_pool_timeout(),
            socket_timeout=get_redis_socket_timeout(),
            socket_connect_timeout=get_redis_socket_connect_timeout(),
            decode_responses=False,
            health_check_interval=30,
        )
        client = async_redis.Redis(connection_pool=pool)
    except Exception as exc:
        logger.warning(
            "Failed to initialize WebSocket ticket Redis client (fail-closed 503): %s",
            type(exc).__name__,
        )
        return None

    old_client, old_pool = _ws_ticket_redis_client, _ws_ticket_redis_pool
    _ws_ticket_redis_pool = pool
    _ws_ticket_redis_client = client
    _ws_ticket_redis_key = key

    if old_client is not None:
        try:
            await old_client.aclose()
        except Exception:
            pass
    if old_pool is not None:
        try:
            await old_pool.disconnect()
        except Exception:
            pass

    return client


async def close_ws_ticket_redis_client() -> None:
    """Close the dedicated WS-ticket Redis client and pool (best-effort)."""
    global _ws_ticket_redis_client, _ws_ticket_redis_pool, _ws_ticket_redis_key
    client, _ws_ticket_redis_client = _ws_ticket_redis_client, None
    pool, _ws_ticket_redis_pool = _ws_ticket_redis_pool, None
    _ws_ticket_redis_key = None
    if client is not None:
        try:
            await client.aclose()
        except Exception:
            pass
    if pool is not None:
        try:
            await pool.disconnect()
        except Exception:
            pass

_SENSITIVE_QUERY_PARAM_RE = re.compile(
    r"([?&](?:ticket|token|dl_token|code|state)=)[^&\s\"'<>#]+",
    re.IGNORECASE,
)


def redact_sensitive_query_params(value: Any) -> Any:
    """Drop download-ticket route queries and redact ``ticket=`` / ``token=`` / ``dl_token=`` / ``code=`` / ``state=`` and path share tokens."""
    if not isinstance(value, str) or not value:
        return value
    cleaned = value
    if "?" in cleaned:
        from src.dalton.download_ticket import redact_dl_token_in_text

        cleaned = redact_dl_token_in_text(cleaned)
        if "?" in cleaned:
            cleaned = _SENSITIVE_QUERY_PARAM_RE.sub(r"\1REDACTED", cleaned)
    from src.dalton.private_bucket_urls import redact_share_token_in_text

    return redact_share_token_in_text(cleaned)


class SensitiveQueryLogFilter(logging.Filter):
    """Redact WebSocket ``ticket`` / ``token`` query values in Uvicorn handshake and access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_sensitive_query_params(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(redact_sensitive_query_params(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {
                k: redact_sensitive_query_params(v) for k, v in record.args.items()
            }
        return True


def _refuse_holder(user_id: str | None) -> None:
    from src.server.utils.api import refuse_holder_credential

    refuse_holder_credential(user_id)


def _note_caller(request: Request, user_id: str, auth: str) -> None:
    from src.server.utils.api import note_caller

    note_caller(request, user_id, auth)


def _record_local_session_on_request(request: Request | None, session_id: str) -> None:
    if request is None or not session_id:
        return
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict):
        state = scope.setdefault("state", {})
        if isinstance(state, dict):
            state["dalton_local_session_id"] = session_id
            return
    req_state = getattr(request, "state", None)
    if req_state is not None:
        try:
            setattr(req_state, "dalton_local_session_id", session_id)
        except Exception:
            pass


def _read_local_session_from_request(request: Request | None) -> str | None:
    if request is None:
        return None
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict):
        state = scope.get("state")
        if isinstance(state, dict) and state.get("dalton_local_session_id"):
            return str(state["dalton_local_session_id"]).strip() or None
    req_state = getattr(request, "state", None)
    sid = getattr(req_state, "dalton_local_session_id", None) if req_state is not None else None
    return str(sid).strip() if isinstance(sid, str) and sid.strip() else None


def _allow_ws_query_token() -> bool:
    """Return True ONLY when ``DALTON_WS_ALLOW_QUERY_TOKEN`` is explicitly enabled (default False)."""
    raw = os.getenv("DALTON_WS_ALLOW_QUERY_TOKEN", "false").strip().lower()
    return raw in ("1", "true", "yes", "on")


def get_ws_session_recheck_seconds() -> float:
    raw = os.getenv("DALTON_WS_SESSION_RECHECK_SECONDS", "").strip()
    if raw:
        try:
            return min(MAX_SESSION_RECHECK_SECONDS, max(1.0, float(raw)))
        except ValueError:
            pass
    return DEFAULT_WS_SESSION_RECHECK_SECONDS


def get_sse_session_recheck_seconds() -> float:
    raw = os.getenv("DALTON_SSE_SESSION_RECHECK_SECONDS", "").strip()
    if raw:
        try:
            return min(MAX_SESSION_RECHECK_SECONDS, max(0.05, float(raw)))
        except ValueError:
            pass
    return DEFAULT_SSE_SESSION_RECHECK_SECONDS


def is_cli_auth_required(*, host_mode: str) -> bool:
    """Return ``auth_required`` for ``GET /api/v1/auth/cli`` (True in ``local`` mode)."""
    if is_dalton_local_auth_enabled():
        return True
    return host_mode != "oss"


class LocalSSESessionWatch:
    """Session / removal-ledger liveness verifier for long-lived SSE streams."""

    def __init__(
        self,
        *,
        user_id: str,
        session_id: str | None = None,
        interval_seconds: float | None = None,
        auth_mode: str = "local",
    ) -> None:
        self.user_id = user_id
        self.session_id = session_id or ""
        self.auth_mode = auth_mode
        raw_interval = (
            get_sse_session_recheck_seconds()
            if interval_seconds is None
            else max(0.05, float(interval_seconds))
        )
        self._interval = min(MAX_SESSION_RECHECK_SECONDS, raw_interval)
        self._last_checked = time.monotonic()
        self._last_invalidation_epoch = get_invalidation_epoch(user_id)

    def seconds_until_next_check(self) -> float:
        elapsed = time.monotonic() - self._last_checked
        return min(self._interval, max(0.05, self._interval - elapsed))

    async def ok(
        self,
        *,
        force: bool = False,
        fail_closed_on_error: bool = False,
    ) -> bool:
        """Return True while the caller remains active; False when revoked/removed/expired.

        - ``fail_closed_on_error=True`` (used for the initial pre-stream open check):
          query errors return False so pre-stream cleanup (``on_initial_reject``) runs.
        - ``fail_closed_on_error=False`` (default, for established connections):
          transient query errors keep the connection alive; only confirmed revocation
          or blocking ledger state closes the stream.
        - Records ``check_epoch`` BEFORE running the query so an invalidation broadcast
          that arrives while the query is in flight is never absorbed; instead the check
          re-runs immediately against fresh state.
        """
        now = time.monotonic()
        if (
            not force
            and get_invalidation_epoch(self.user_id) <= self._last_invalidation_epoch
            and (now - self._last_checked) < self._interval
        ):
            return True

        while True:
            check_epoch = get_invalidation_epoch(self.user_id)
            if self.auth_mode == "supabase":
                try:
                    revoked = await is_user_access_revoked(
                        self.user_id, bypass_cache=True
                    )
                except Exception as exc:
                    if fail_closed_on_error:
                        logger.warning(
                            "Initial SSE member-removal check failed for user_id=%s (fail-closed): %s",
                            self.user_id,
                            type(exc).__name__,
                        )
                        return False
                    logger.warning(
                        "SSE member-removal recheck failed for user_id=%s; keeping stream open: %s",
                        self.user_id,
                        type(exc).__name__,
                    )
                    self._last_checked = time.monotonic()
                    self._last_invalidation_epoch = max(
                        self._last_invalidation_epoch, check_epoch
                    )
                    return True
                if revoked:
                    return False
            else:
                try:
                    await verify_local_session_active(
                        user_id=self.user_id, session_id=self.session_id
                    )
                except HTTPException as exc:
                    if exc.status_code in (401, 403):
                        return False
                    if fail_closed_on_error:
                        logger.warning(
                            "Initial SSE local session check unavailable for user_id=%s (status=%s; fail-closed)",
                            self.user_id,
                            exc.status_code,
                        )
                        return False
                    logger.warning(
                        "SSE local session recheck unavailable for user_id=%s (status=%s); keeping stream open",
                        self.user_id,
                        exc.status_code,
                    )
                    self._last_checked = time.monotonic()
                    self._last_invalidation_epoch = max(
                        self._last_invalidation_epoch, check_epoch
                    )
                    return True
                except Exception as exc:
                    if fail_closed_on_error:
                        logger.warning(
                            "Initial SSE local session check failed for user_id=%s (fail-closed): %s",
                            self.user_id,
                            type(exc).__name__,
                        )
                        return False
                    logger.warning(
                        "SSE local session recheck failed for user_id=%s; keeping stream open: %s",
                        self.user_id,
                        type(exc).__name__,
                    )
                    self._last_checked = time.monotonic()
                    self._last_invalidation_epoch = max(
                        self._last_invalidation_epoch, check_epoch
                    )
                    return True

            self._last_checked = time.monotonic()
            self._last_invalidation_epoch = max(
                self._last_invalidation_epoch, check_epoch
            )
            if get_invalidation_epoch(self.user_id) > check_epoch:
                continue
            return True


def create_local_sse_session_watch(
    request: Request | None,
    user_id: str,
    *,
    interval_seconds: float | None = None,
) -> LocalSSESessionWatch | None:
    """Create a liveness watch for an established SSE stream in ``local`` or ``supabase`` mode."""
    uid = str(user_id or "").strip()
    if not uid:
        return None
    if is_dalton_local_auth_enabled():
        sid = _read_local_session_from_request(request)
        if not sid:
            return None
        return LocalSSESessionWatch(
            user_id=uid,
            session_id=sid,
            interval_seconds=interval_seconds,
            auth_mode="local",
        )
    if is_dalton_supabase_auth_enabled():
        return LocalSSESessionWatch(
            user_id=uid,
            session_id=None,
            interval_seconds=interval_seconds,
            auth_mode="supabase",
        )
    return None


def make_prestart_chat_cleanup(
    *,
    user_id: str,
    upload_claim_key: str | None,
    request_key: str | None,
    additional_context: Any,
    release_slot: Callable[[], Awaitable[Any]] | None = None,
) -> Callable[[], Awaitable[None]] | None:
    """Build an ``on_initial_reject`` callback that releases provisional upload claims and burst slot."""
    if not upload_claim_key and release_slot is None:
        return None

    async def _cleanup() -> None:
        if upload_claim_key:
            from src.dalton.services.chat_uploads import release_request_chat_uploads

            try:
                await asyncio.shield(
                    release_request_chat_uploads(
                        user_id=user_id,
                        claim_key=upload_claim_key,
                        request_key=request_key,
                        additional_context=additional_context,
                    )
                )
            except Exception:
                logger.warning(
                    "Releasing provisional chat upload claim %s on revoked local SSE failed",
                    upload_claim_key,
                    exc_info=True,
                )
        if release_slot is not None:
            try:
                await release_slot()
            except Exception:
                logger.warning(
                    "Releasing burst slot on revoked local SSE failed",
                    exc_info=True,
                )

    return _cleanup


def wrap_local_sse_stream(
    stream: AsyncIterator[Any],
    request: Request | None,
    user_id: str,
    *,
    interval_seconds: float | None = None,
    timeout_frame: Any = None,
    on_initial_reject: Callable[[], Awaitable[Any]] | None = None,
) -> AsyncIterator[Any]:
    """Wrap a long-lived SSE stream in ``local`` mode to recheck the session every <=30s.

    Iterates ``stream`` directly inside the caller's task/context (never spawning per-read
    child tasks) so OpenTelemetry contexts attached by wrappers like ``traced_body`` stay
    intact across every chunk and detach cleanly on exit. A lightweight side monitor wakes
    every <=30s while idle and cancels the in-flight ``__anext__()`` wait on revocation.
    If the initial pre-stream check fails before ``stream`` starts, invokes
    ``on_initial_reject`` (e.g. releasing provisional attachment upload claims).
    Outside ``local`` mode (or without a local session), returns ``stream`` untouched.
    """
    watch = create_local_sse_session_watch(
        request, user_id, interval_seconds=interval_seconds
    )
    if watch is None:
        return stream

    async def _guarded() -> AsyncIterator[Any]:
        owner_task = asyncio.current_task()
        revoked = False
        awaiting_next = False
        monitor_task: asyncio.Task[None] | None = None
        ait: AsyncIterator[Any] | None = None
        wake_event = asyncio.Event()
        # Register wake_event BEFORE the initial check so an invalidation broadcast
        # arriving while the initial check is in flight is never missed.
        register_revocation_wake_event(watch.user_id, wake_event)
        try:
            while True:
                initial_epoch = get_invalidation_epoch(watch.user_id)
                wake_event.clear()
                if not await watch.ok(force=True, fail_closed_on_error=True):
                    if on_initial_reject is not None:
                        await on_initial_reject()
                    if timeout_frame is not None:
                        yield timeout_frame
                    return
                if not wake_event.is_set() and get_invalidation_epoch(watch.user_id) <= initial_epoch:
                    break

            async def _monitor() -> None:
                nonlocal revoked
                try:
                    while True:
                        if not wake_event.is_set():
                            try:
                                await asyncio.wait_for(
                                    wake_event.wait(),
                                    timeout=watch.seconds_until_next_check(),
                                )
                            except asyncio.TimeoutError:
                                pass
                        if wake_event.is_set():
                            wake_event.clear()
                        if not await watch.ok(force=True):
                            revoked = True
                            if (
                                awaiting_next
                                and owner_task is not None
                                and not owner_task.done()
                            ):
                                owner_task.cancel()
                            return
                except asyncio.CancelledError:
                    return

            monitor_task = asyncio.create_task(_monitor())
            ait = stream.__aiter__()
            while True:
                if revoked:
                    if timeout_frame is not None:
                        yield timeout_frame
                    return
                awaiting_next = True
                try:
                    frame = await ait.__anext__()
                except StopAsyncIteration:
                    return
                finally:
                    awaiting_next = False
                # Read the flag after the check returns: the monitor may confirm a
                # revocation while this check is still waiting on its query.
                still_ok = await watch.ok()
                if revoked or not still_ok:
                    revoked = True
                    if timeout_frame is not None:
                        yield timeout_frame
                    return
                yield frame
        except asyncio.CancelledError:
            if revoked:
                if owner_task is not None:
                    owner_task.uncancel()
                if timeout_frame is not None:
                    yield timeout_frame
                return
            raise
        finally:
            unregister_revocation_wake_event(watch.user_id, wake_event)
            if monitor_task is not None:
                monitor_task.cancel()
                try:
                    await monitor_task
                except BaseException:
                    pass
            if ait is not None:
                aclose = getattr(ait, "aclose", None)
                if callable(aclose):
                    try:
                        await aclose()
                    except Exception:
                        pass

    return _guarded()


async def _verify_local_token_and_session(token: str) -> LocalAccessClaims:
    """Decode local HS256 JWT and verify its session row is active & unrevoked in Postgres."""
    claims = decode_local_access_token(token)
    reject_company_system_auth(claims.user_id)
    _refuse_holder(claims.user_id)
    await verify_local_session_active(
        user_id=claims.user_id, session_id=claims.session_id
    )
    return claims


async def _consume_ws_ticket_jti(
    jti: str,
    *,
    ttl_seconds: int = WS_TICKET_TTL_SECONDS,
) -> None:
    """Atomically claim a one-time WebSocket ticket ``jti`` in Redis (60s max TTL).

    Uses a dedicated Redis connection independent of ``REDIS_CACHE_ENABLED``.
    Fails closed (503) if Redis is unavailable and rejects expired or replayed
    tickets with 401.
    """
    cleaned = str(jti or "").strip()
    if not cleaned:
        raise HTTPException(status_code=401, detail="Missing WebSocket ticket jti")
    remaining = int(ttl_seconds)
    if remaining <= 0:
        raise HTTPException(status_code=401, detail="WebSocket ticket expired")
    client = await _get_ws_ticket_redis_client()
    if client is None:
        raise HTTPException(
            status_code=503,
            detail="WebSocket ticket replay protection unavailable",
        )
    key = f"{WS_TICKET_JTI_REDIS_PREFIX}{cleaned}"
    ttl = min(WS_TICKET_TTL_SECONDS, remaining)
    try:
        claimed = await client.set(key, "1", nx=True, ex=ttl)
    except Exception as exc:
        logger.warning(
            "Failed to record WebSocket ticket jti in Redis (fail-closed 503): %s",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail="WebSocket ticket replay protection unavailable",
        ) from exc
    if not claimed:
        raise HTTPException(status_code=401, detail="WebSocket ticket already used")


async def _verify_local_ws_ticket_and_session(ticket: str) -> LocalAccessClaims:
    """Verify a short-lived HMAC WebSocket ticket, its backing session in Postgres, and consume its one-time jti."""
    claims = verify_local_ws_ticket(ticket)
    reject_company_system_auth(claims.user_id)
    _refuse_holder(claims.user_id)
    await verify_local_session_active(
        user_id=claims.user_id, session_id=claims.session_id
    )
    remaining = claims.expires_at - int(time.time())
    if remaining <= 0:
        raise HTTPException(status_code=401, detail="WebSocket ticket expired")
    remaining_ttl = min(WS_TICKET_TTL_SECONDS, remaining)
    await _consume_ws_ticket_jti(claims.jti, ttl_seconds=remaining_ttl)
    return claims


def is_service_token_rejected_by_dalton_auth(configured_token: str | None) -> bool:
    """Unified service-token policy for ``src/server/utils/api.py:_service_token_user_id``.

    When either Dalton Supabase auth or Dalton Local auth is enabled, requires a
    configured ``INTERNAL_SERVICE_TOKEN`` of at least 32 characters.
    """
    from src.dalton import auth as dalton_auth

    if (
        dalton_auth.is_dalton_supabase_auth_enabled() or is_dalton_local_auth_enabled()
    ) and not dalton_auth.is_dalton_service_token_valid(configured_token):
        return True
    return False


def background_dispatch_requires_token_override() -> bool | None:
    """Override for ``src/config/settings.py:background_dispatch_requires_token``.

    Enforces >=32-char ``INTERNAL_SERVICE_TOKEN`` in both ``supabase`` and ``local`` modes;
    returns ``None`` otherwise so upstream logic runs unchanged.
    """
    from src.dalton import auth as dalton_auth

    if dalton_auth.is_dalton_supabase_auth_enabled() or is_dalton_local_auth_enabled():
        return not dalton_auth.is_dalton_service_token_valid(
            os.environ.get("INTERNAL_SERVICE_TOKEN", "")
        )
    return None


def resolve_messaging_service_flags(
    *,
    is_internal: bool,
    is_dispatch: bool,
    sent_token: str,
    configured_token: str,
) -> tuple[bool, bool]:
    """Unified ``(from_service, is_server_retry)`` flags for ``messaging.py``.

    In both ``supabase`` and ``local`` auth modes, both flags reuse the strict
    ``is_internal`` result from ``_is_service_request`` instead of falling back to
    raw ``service_token_matches`` (which ignores the 32-char minimum).
    """
    from src.dalton import auth as dalton_auth
    from src.server.utils.api import service_token_matches

    if dalton_auth.is_dalton_supabase_auth_enabled() or is_dalton_local_auth_enabled():
        return (is_internal or is_dispatch), is_internal

    matched = service_token_matches(sent_token, configured_token)
    return (matched or is_dispatch), (matched or is_dispatch)


def is_verified_service_token_request(sent_token: str, configured_token: str) -> bool:
    """Return True strictly when ``sent_token`` matches a configured internal service token.

    Unlike ``from_service`` / ``_is_service_request``, this never trusts unkeyed OSS
    loopback requests or ``X-Dispatch: background`` headers without a real matching
    ``X-Service-Token``. Used to gate channel-gateway-only features such as single-turn
    channel quota fallback.
    """
    from src.config.settings import HOST_MODE
    from src.dalton import auth as dalton_auth
    from src.server.utils.api import service_token_matches

    if dalton_auth.is_dalton_supabase_auth_enabled() or is_dalton_local_auth_enabled():
        return dalton_auth.is_dalton_service_request(sent_token, configured_token)
    if HOST_MODE == "oss" and get_dalton_auth_mode() != "oss":
        return False
    return service_token_matches(sent_token, configured_token)


_PROXY_FORWARD_HEADERS = frozenset(
    {
        "forwarded",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "x-forwarded-port",
        "x-real-ip",
        "cf-connecting-ip",
        "true-client-ip",
    }
)
_LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})


def _normalize_origin_str(raw: str | None) -> str | None:
    if not raw:
        return None
    val = str(raw).strip()
    if not val or val.lower() == "null":
        return None
    try:
        parts = urlsplit(val)
    except Exception:
        return None
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower().rstrip(".")
    if scheme not in ("http", "https") or not host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    default_port = 443 if scheme == "https" else 80
    if ":" in host and not host.startswith("["):
        host_fmt = f"[{host}]"
    else:
        host_fmt = host
    if port is not None and port != default_port:
        return f"{scheme}://{host_fmt}:{port}"
    return f"{scheme}://{host_fmt}"


def _trusted_app_origins_for_loopback() -> frozenset[str]:
    from src.config import env
    from src.config.settings import get_allowed_origins

    origins: set[str] = set()
    for candidate in (
        getattr(env, "PUBLIC_APP_URL", ""),
        getattr(env, "SERVER_BASE_URL", ""),
        *(get_allowed_origins() or ()),
        *(os.getenv("DALTON_TRUSTED_APP_ORIGINS", "").split(",")),
    ):
        cand = str(candidate or "").strip()
        if not cand or "*" in cand:
            continue
        norm = _normalize_origin_str(cand)
        if norm:
            origins.add(norm)
    return frozenset(origins)


def _scope_headers_map(scope: Mapping[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for raw_k, raw_v in scope.get("headers") or ():
        k = (
            raw_k.decode("latin-1") if isinstance(raw_k, (bytes, bytearray)) else str(raw_k)
        ).lower()
        v = (
            raw_v.decode("latin-1") if isinstance(raw_v, (bytes, bytearray)) else str(raw_v)
        )
        headers[k] = v
    return headers


def _extract_host_hostname(host_header: str) -> str | None:
    if not host_header:
        return None
    try:
        name = urlsplit(f"//{host_header.strip()}").hostname
        return name.lower().rstrip(".") if name else None
    except ValueError:
        return None


def is_trusted_local_loopback_request(scope: Mapping[str, Any] | None) -> bool:
    """Return True iff ``scope`` is a direct local loopback request with zero reverse-proxy headers.

    Enforces all four conditions independently of ``LANGALPHA_OWNER_SECRET``:
    1. Transport peer IP in ``scope['client']`` is loopback (``127.0.0.0/8`` or ``::1``;
       Starlette in-process ``TestClient`` peer ``'testclient'`` is accepted only when
       ``Host`` is ``testserver`` or a loopback host).
    2. Zero reverse-proxy forwarding headers (``Forwarded``, ``X-Forwarded-*``,
       ``X-Real-IP``, ``CF-Connecting-IP``, ``True-Client-IP``).
    3. ``Host`` header hostname is a loopback host (``127.0.0.1``, ``localhost``, ``::1``).
    4. Optional ``Origin`` header is not ``"null"`` and matches same-origin or
       ``TRUSTED_APP_ORIGINS``.
    """
    if not isinstance(scope, Mapping):
        return False

    headers = _scope_headers_map(scope)

    # 2. Reject any reverse-proxy forwarding header immediately
    for hname in _PROXY_FORWARD_HEADERS:
        if hname in headers:
            return False

    # 1. Check transport peer IP
    client = scope.get("client")
    if not isinstance(client, (tuple, list)) or len(client) < 1 or not client[0]:
        return False
    peer_host = str(client[0]).strip()
    is_inprocess_testclient = peer_host == "testclient"
    if not is_inprocess_testclient:
        try:
            if not ipaddress.ip_address(peer_host).is_loopback:
                return False
        except ValueError:
            return False

    # 3. Check Host header
    host_raw = headers.get("host", "").strip()
    hostname = _extract_host_hostname(host_raw)
    if is_inprocess_testclient:
        if hostname not in (*_LOOPBACK_HOSTNAMES, "testserver"):
            return False
    else:
        if hostname not in _LOOPBACK_HOSTNAMES:
            return False

    # 4. Optional browser Origin header must not be opaque "null" and must match same-origin or trusted app origins
    raw_origin = headers.get("origin")
    if raw_origin is not None and raw_origin.strip() != "":
        norm_origin = _normalize_origin_str(raw_origin)
        if norm_origin is None:
            return False
        raw_scheme = str(scope.get("scheme") or "http").lower()
        http_scheme = {"wss": "https", "ws": "http"}.get(raw_scheme, raw_scheme)
        same_origin = _normalize_origin_str(f"{http_scheme}://{host_raw}")
        trusted = _trusted_app_origins_for_loopback()
        if norm_origin != same_origin and norm_origin not in trusted:
            return False

    return True


def is_trusted_oss_local_owner(scope: Mapping[str, Any] | None) -> bool:
    """Authoritative owner gate for ``HOST_MODE == 'oss'`` & ``DALTON_AUTH_MODE == 'oss'``.

    - When ``LANGALPHA_OWNER_SECRET`` is configured: delegates to constant-time
      ``owner_requests.is_owner(scope)`` (``X-LangAlpha-Owner`` header).
    - When ``LANGALPHA_OWNER_SECRET`` is unset: refuses desktop-app empty-secret state
      (``LANGALPHA_DESKTOP_APP == '1'``) and requires a direct non-proxied loopback
      request via :func:`is_trusted_local_loopback_request`.
    """
    from src.server.auth import owner_requests

    if not isinstance(scope, Mapping):
        return False
    secret = os.environ.get(owner_requests.OWNER_SECRET_ENV, "")
    if secret:
        return owner_requests.is_owner(scope)
    if os.environ.get("LANGALPHA_DESKTOP_APP") == "1":
        return False
    return is_trusted_local_loopback_request(scope)


def _has_mcp_pat_bearer(scope: Mapping[str, Any] | None) -> bool:
    if not isinstance(scope, Mapping):
        return False
    for raw_name, raw_val in scope.get("headers") or ():
        name = (
            raw_name.decode("latin-1").lower()
            if isinstance(raw_name, (bytes, bytearray))
            else str(raw_name).lower()
        )
        if name == "authorization":
            val = (
                raw_val.decode("latin-1").strip()
                if isinstance(raw_val, (bytes, bytearray))
                else str(raw_val).strip()
            )
            scheme, _, tok = val.partition(" ")
            if scheme.lower() == "bearer" and tok.strip().startswith("dmcp_"):
                return True
    return False


def reject_mcp_pat_bearer(
    scope: Mapping[str, Any] | None,
    credentials: HTTPAuthorizationCredentials | None = None,
) -> None:
    """Reject MCP gateway PAT Bearer tokens (``dmcp_...``) on non-``/mcp`` routes."""
    token = credentials.credentials if credentials is not None and credentials.credentials else ""
    if (isinstance(token, str) and token.startswith("dmcp_")) or _has_mcp_pat_bearer(scope):
        raise HTTPException(
            status_code=401,
            detail="MCP gateway tokens are only valid on /mcp",
            headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
        )


def verify_oss_local_owner(scope: Mapping[str, Any] | None) -> None:
    """Raise HTTP 401 when ``scope`` fails :func:`is_trusted_oss_local_owner`."""
    from src.server.auth import owner_requests

    reject_mcp_pat_bearer(scope)
    if not is_trusted_oss_local_owner(scope):
        raise HTTPException(status_code=401, detail=owner_requests.refusal())


async def verify_oss_websocket_owner(websocket: WebSocket) -> None:
    """Reject untrusted OSS WebSocket handshakes with HTTP 401 (when supported) or WS 1008."""
    from starlette.responses import JSONResponse
    from src.server.auth import owner_requests

    if is_trusted_oss_local_owner(websocket.scope):
        return
    reason = owner_requests.refusal()
    extensions = websocket.scope.get("extensions") if isinstance(websocket.scope, Mapping) else None
    if (
        isinstance(extensions, Mapping)
        and "websocket.http.response" in extensions
        and hasattr(websocket, "send_denial_response")
    ):
        try:
            await websocket.send_denial_response(
                JSONResponse(status_code=401, content={"detail": reason})
            )
            raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason=reason)
        except WebSocketException:
            raise
        except Exception:
            pass
    await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason=reason)
    raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason=reason)


async def dispatch_oss_user_id(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    *,
    local_dev_user_id: str,
) -> str:
    """Resolve user_id in ``HOST_MODE == 'oss'`` for required-auth HTTP dependencies."""
    mode = get_dalton_auth_mode()
    if mode == "oss":
        verify_oss_local_owner(request.scope)
        reject_company_system_auth(local_dev_user_id)
        _note_caller(request, local_dev_user_id, "session")
        return local_dev_user_id
    if mode == "local":
        if credentials is None or not credentials.credentials:
            raise HTTPException(status_code=401, detail="Missing authentication")
        claims = await _verify_local_token_and_session(credentials.credentials)
        _record_local_session_on_request(request, claims.session_id)
        note_member_removal_checked(request, claims.user_id)
        _note_caller(request, claims.user_id, "session")
        return claims.user_id
    raise HTTPException(status_code=503, detail="Invalid DALTON_AUTH_MODE configuration")


async def dispatch_oss_optional_user_id(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    *,
    local_dev_user_id: str,
) -> str | None:
    """Resolve optional user_id in ``HOST_MODE == 'oss'``.

    Under ``local`` mode:
    - Absent ``Authorization`` header -> ``None`` (anonymous).
    - Present ``Authorization`` header with empty/invalid/non-Bearer format or
      invalid/revoked JWT -> ``401`` (never silently downgraded to anonymous).
    Under explicit ``oss`` mode: returns ``local_dev_user_id`` only for trusted
    local owner requests; otherwise returns ``None`` (anonymous) when no Bearer
    credentials are presented.
    """
    mode = get_dalton_auth_mode()
    if mode == "oss":
        reject_mcp_pat_bearer(request.scope, credentials)
        if is_trusted_oss_local_owner(request.scope):
            reject_company_system_auth(local_dev_user_id)
            return local_dev_user_id
        return None
    if mode == "local":
        if credentials is None or not credentials.credentials:
            headers = getattr(request, "headers", None)
            if headers is not None and "authorization" in headers:
                raise HTTPException(
                    status_code=401,
                    detail="Invalid Authorization header",
                )
            return None
        claims = await _verify_local_token_and_session(credentials.credentials)
        note_member_removal_checked(request, claims.user_id)
        return claims.user_id
    raise HTTPException(status_code=503, detail="Invalid DALTON_AUTH_MODE configuration")


async def dispatch_oss_jwt_user_id(
    credentials: HTTPAuthorizationCredentials | None,
    *,
    local_dev_user_id: str,
    request: Request | None = None,
) -> str:
    """Resolve user_id for ``jwt_bearer.verify_jwt_token`` in ``HOST_MODE == 'oss'``."""
    info = await dispatch_oss_auth_info(
        credentials, local_dev_user_id=local_dev_user_id, request=request
    )
    return info.user_id


async def dispatch_oss_auth_info(
    credentials: HTTPAuthorizationCredentials | None,
    *,
    local_dev_user_id: str,
    request: Request | None = None,
) -> Any:
    """Resolve :class:`AuthInfo` for ``jwt_bearer.get_current_auth_info`` in ``HOST_MODE == 'oss'``."""
    from src.server.auth.jwt_bearer import AuthInfo

    mode = get_dalton_auth_mode()
    if mode == "oss":
        verify_oss_local_owner(request.scope if request is not None else None)
        reject_company_system_auth(local_dev_user_id)
        return AuthInfo(user_id=local_dev_user_id)
    if mode == "local":
        if credentials is None or not credentials.credentials:
            raise HTTPException(status_code=401, detail="Missing Bearer token")
        claims = await _verify_local_token_and_session(credentials.credentials)
        return AuthInfo(user_id=claims.user_id, auth_provider="local")
    raise HTTPException(status_code=503, detail="Invalid DALTON_AUTH_MODE configuration")


async def dispatch_oss_websocket(
    websocket: WebSocket,
    *,
    local_dev_user_id: str,
) -> str:
    """Authenticate a WebSocket handshake in ``HOST_MODE == 'oss'``.

    Under ``local`` mode, validates the HS256 JWT AND active DB session; missing,
    invalid, or revoked credentials close the socket with code ``1008``.
    On success, records ``local_user_id`` and ``local_session_id`` on ``websocket.state``
    so active connections can close promptly if the session is later revoked.
    """
    mode = get_dalton_auth_mode()
    if mode == "oss":
        await verify_oss_websocket_owner(websocket)
        if is_company_system_user(local_dev_user_id):
            await websocket.close(
                code=status.WS_1008_POLICY_VIOLATION, reason="Invalid or expired token"
            )
            raise WebSocketException(
                code=status.WS_1008_POLICY_VIOLATION, reason="Invalid or expired token"
            )
        return local_dev_user_id

    if mode != "local":
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="Invalid auth configuration",
        )
        raise WebSocketException(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="Invalid auth configuration",
        )

    token: str | None = None
    ticket: str | None = None
    auth_header = websocket.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    if not token:
        ticket = (websocket.query_params.get("ticket") or "").strip() or None
    if not token and not ticket and _allow_ws_query_token():
        token = (websocket.query_params.get("token") or "").strip() or None

    if not token and not ticket:
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION, reason="Missing auth token"
        )
        raise WebSocketException(
            code=status.WS_1008_POLICY_VIOLATION, reason="Missing auth token"
        )

    try:
        if ticket is not None:
            claims = await _verify_local_ws_ticket_and_session(ticket)
        else:
            claims = await _verify_local_token_and_session(token or "")
        if is_company_system_user(claims.user_id):
            raise HTTPException(status_code=401, detail="Invalid token")
        ws_state = getattr(websocket, "state", None)
        if ws_state is not None:
            ws_state.local_user_id = claims.user_id
            ws_state.local_session_id = claims.session_id
            ws_state.dalton_user_id = claims.user_id
        return claims.user_id
    except Exception as exc:
        logger.warning("Local WS auth failed: %s", exc)
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION, reason="Invalid or expired token"
        )
        raise WebSocketException(
            code=status.WS_1008_POLICY_VIOLATION, reason="Invalid or expired token"
        ) from exc


async def check_ws_local_session_or_close(websocket: WebSocket) -> bool:
    """Re-verify an active WebSocket's session or removal-ledger state; close with 1008 if confirmed revoked.

    Transient DB errors keep the established WebSocket open so a brief outage does not
    drop active connections. Returns True if the connection remains open, False after
    closing the socket with code ``1008``.
    """
    ws_state = getattr(websocket, "state", None)
    if is_dalton_local_auth_enabled():
        uid = getattr(ws_state, "local_user_id", None) if ws_state is not None else None
        sid = getattr(ws_state, "local_session_id", None) if ws_state is not None else None
        if not uid or not sid:
            return True
        try:
            await verify_local_session_active(user_id=str(uid), session_id=str(sid))
            return True
        except HTTPException as exc:
            if exc.status_code not in (401, 403):
                logger.warning(
                    "WS local session recheck unavailable for user_id=%s (status=%s); keeping socket open",
                    uid,
                    exc.status_code,
                )
                return True
            reason = "Member access revoked" if exc.status_code == 403 else "Session revoked"
            try:
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason=reason)
            except Exception:
                pass
            return False

    if is_dalton_supabase_auth_enabled():
        uid = (
            (getattr(ws_state, "dalton_user_id", None) or getattr(ws_state, "local_user_id", None))
            if ws_state is not None
            else None
        )
        if not uid:
            return True
        try:
            revoked = await is_user_access_revoked(str(uid), bypass_cache=True)
        except Exception as exc:
            logger.warning(
                "WS member-removal recheck failed for user_id=%s; keeping socket open: %s",
                uid,
                type(exc).__name__,
            )
            return True
        if not revoked:
            return True
        try:
            await websocket.close(
                code=status.WS_1008_POLICY_VIOLATION,
                reason="Member access revoked",
            )
        except Exception:
            pass
        return False

    return True


def start_ws_session_revocation_watch(
    websocket: WebSocket,
    disconnected: asyncio.Event,
    *,
    interval_seconds: float | None = None,
    initial_checked: asyncio.Event | None = None,
) -> asyncio.Task[None] | None:
    """Start a lightweight background watcher that closes an active WS on revocation or member removal.

    Registers the revocation wake listener, performs one immediate verification before
    entering the periodic ``DALTON_WS_SESSION_RECHECK_SECONDS`` (default 30s) loop, and
    wakes immediately on Redis invalidation broadcasts. Works in both ``local`` and
    ``supabase`` auth modes.
    """
    ws_state = getattr(websocket, "state", None)
    watch_uid: str | None = None
    watch_label: str = ""
    if is_dalton_local_auth_enabled():
        uid = getattr(ws_state, "local_user_id", None) if ws_state is not None else None
        sid = getattr(ws_state, "local_session_id", None) if ws_state is not None else None
        if not uid or not sid:
            return None
        watch_uid = str(uid).strip()
        watch_label = str(sid)[:8]
    elif is_dalton_supabase_auth_enabled():
        uid = (
            (getattr(ws_state, "dalton_user_id", None) or getattr(ws_state, "local_user_id", None))
            if ws_state is not None
            else None
        )
        if not uid:
            return None
        watch_uid = str(uid).strip()
        watch_label = watch_uid[:8]
    else:
        return None

    poll_s = min(
        MAX_SESSION_RECHECK_SECONDS,
        get_ws_session_recheck_seconds()
        if interval_seconds is None
        else max(0.05, float(interval_seconds)),
    )

    wake_event = asyncio.Event()
    register_revocation_wake_event(watch_uid, wake_event)

    async def _watch() -> None:
        try:
            # Verify immediately after registering the wake listener (and re-check
            # if a broadcast arrived mid-query) before entering periodic waiting.
            while not disconnected.is_set():
                check_epoch = get_invalidation_epoch(watch_uid)
                wake_event.clear()
                if not await check_ws_local_session_or_close(websocket):
                    disconnected.set()
                    return
                if wake_event.is_set() or get_invalidation_epoch(watch_uid) > check_epoch:
                    continue
                if initial_checked is not None and not initial_checked.is_set():
                    initial_checked.set()
                disc_task = asyncio.create_task(disconnected.wait())
                wake_task = asyncio.create_task(wake_event.wait())
                try:
                    _done, pending = await asyncio.wait(
                        [disc_task, wake_task],
                        timeout=poll_s,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                finally:
                    if not disc_task.done():
                        disc_task.cancel()
                    if not wake_task.done():
                        wake_task.cancel()
        finally:
            if initial_checked is not None and not initial_checked.is_set():
                initial_checked.set()
            unregister_revocation_wake_event(watch_uid, wake_event)

    task = asyncio.create_task(_watch(), name=f"dalton-ws-session-watch-{watch_label}")
    task.add_done_callback(
        lambda _t: (
            initial_checked.set()
            if initial_checked is not None and not initial_checked.is_set()
            else None,
            unregister_revocation_wake_event(watch_uid, wake_event),
        )
    )
    return task


def dispatch_oss_service_request(
    sent_token: str,
    configured_token: str,
    *,
    host_mode: str,
    scope: Mapping[str, Any] | None = None,
) -> bool:
    """Verify server self-dispatch in ``messaging._is_service_request``.

    Only explicit ``DALTON_AUTH_MODE == "oss"`` trusts an empty service token, and
    only for trusted local loopback requests (fail closed on remote/proxied scopes).
    In ``local`` mode, requires a valid >=32-char matching ``X-Service-Token``.
    """
    from src.dalton.auth import is_dalton_service_request
    from src.server.utils.api import service_token_matches

    if host_mode != "oss":
        return service_token_matches(sent_token, configured_token)

    mode = get_dalton_auth_mode()
    if mode == "oss":
        if service_token_matches(sent_token, configured_token):
            return True
        if not configured_token:
            return scope is None or is_trusted_oss_local_owner(scope)
        return False
    if mode == "local":
        return is_dalton_service_request(sent_token, configured_token)
    return False
