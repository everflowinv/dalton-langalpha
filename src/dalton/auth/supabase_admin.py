"""Supabase Admin API client for member removal ban / unban / delete (Lane 245 Step 2b).

Auth-mode boundary:
- Differences between ``supabase``, ``local``, and ``oss`` converge strictly through
  :func:`src.dalton.settings.get_dalton_auth_mode`.
- Outside ``supabase`` mode (including ``local`` and ``oss``), every operation returns
  immediately as a skipped no-op without making any outbound HTTP request or requiring
  ``SUPABASE_URL`` / ``SUPABASE_SECRET_KEY``.
- ``SUPABASE_SECRET_KEY`` is never logged or included in exception messages.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote

import httpx

from src.dalton.settings import (
    get_dalton_auth_mode,
    get_supabase_secret_key,
    get_supabase_url,
)

logger = logging.getLogger(__name__)

SUPABASE_BAN_DURATION: str = "876600h"
SUPABASE_UNBAN_DURATION: str = "none"
DEFAULT_SUPABASE_ADMIN_TIMEOUT_S: float = 10.0

SupabaseAdminAction = Literal["ban", "unban", "delete"]
SupabaseAdminStatus = Literal["applied", "skipped", "not_found"]


class SupabaseAdminError(RuntimeError):
    """Raised when a Supabase Admin API request fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = bool(retryable)


class SupabaseAdminConfigError(SupabaseAdminError):
    """Raised when ``DALTON_AUTH_MODE=supabase`` is missing required admin settings."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=None, retryable=True)


@dataclass(frozen=True)
class SupabaseAdminResult:
    """Structured outcome of a Supabase Admin API call."""

    action: SupabaseAdminAction
    status: SupabaseAdminStatus
    user_id: str
    status_code: int | None = None

    @property
    def converged(self) -> bool:
        return self.status in ("applied", "skipped", "not_found")


def is_supabase_admin_mode() -> bool:
    """Return True iff the active Dalton auth mode is ``supabase``."""
    return get_dalton_auth_mode() == "supabase"


def _require_user_id(user_id: str) -> str:
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("user_id is required")
    return uid


def _resolve_admin_config() -> tuple[str, str]:
    supabase_url = get_supabase_url().strip().rstrip("/")
    secret_key = get_supabase_secret_key().strip()
    if not supabase_url:
        raise SupabaseAdminConfigError(
            "SUPABASE_URL is not configured for Supabase Admin API"
        )
    if not secret_key:
        raise SupabaseAdminConfigError(
            "SUPABASE_SECRET_KEY is not configured for Supabase Admin API"
        )
    return supabase_url, secret_key


def _admin_user_url(supabase_url: str, user_id: str) -> str:
    encoded_uid = quote(user_id, safe="")
    return f"{supabase_url}/auth/v1/admin/users/{encoded_uid}"


def _admin_headers(secret_key: str) -> dict[str, str]:
    return {
        "apikey": secret_key,
        "Authorization": f"Bearer {secret_key}",
        "Content-Type": "application/json",
    }


def _is_retryable_status(status_code: int) -> bool:
    return status_code == 429 or status_code >= 500 or status_code == 408


async def _send_admin_request(
    *,
    method: Literal["PUT", "DELETE"],
    action: SupabaseAdminAction,
    user_id: str,
    json_body: dict[str, str] | None = None,
    timeout_s: float = DEFAULT_SUPABASE_ADMIN_TIMEOUT_S,
    client: httpx.AsyncClient | None = None,
) -> httpx.Response:
    supabase_url, secret_key = _resolve_admin_config()
    url = _admin_user_url(supabase_url, user_id)
    headers = _admin_headers(secret_key)

    try:
        if client is not None:
            return await client.request(
                method,
                url,
                json=json_body,
                headers=headers,
                timeout=timeout_s,
            )
        async with httpx.AsyncClient(timeout=timeout_s) as owned_client:
            return await owned_client.request(
                method,
                url,
                json=json_body,
                headers=headers,
            )
    except httpx.TimeoutException as exc:
        logger.warning(
            "[supabase_admin] %s timed out for user_id=%s (%s)",
            action,
            user_id,
            type(exc).__name__,
        )
        raise SupabaseAdminError(
            f"Supabase Admin API {action} timed out ({type(exc).__name__})",
            status_code=None,
            retryable=True,
        ) from exc
    except httpx.HTTPError as exc:
        logger.warning(
            "[supabase_admin] %s transport error for user_id=%s (%s)",
            action,
            user_id,
            type(exc).__name__,
        )
        raise SupabaseAdminError(
            f"Supabase Admin API {action} network error ({type(exc).__name__})",
            status_code=None,
            retryable=True,
        ) from exc


async def ban_supabase_user(
    user_id: str,
    *,
    ban_duration: str = SUPABASE_BAN_DURATION,
    timeout_s: float = DEFAULT_SUPABASE_ADMIN_TIMEOUT_S,
    client: httpx.AsyncClient | None = None,
) -> SupabaseAdminResult:
    """Ban a Supabase user (``ban_duration="876600h"``) to block refresh tokens.

    No-op in ``local`` and ``oss`` auth modes.
    """
    uid = _require_user_id(user_id)
    if not is_supabase_admin_mode():
        return SupabaseAdminResult(action="ban", status="skipped", user_id=uid)

    resp = await _send_admin_request(
        method="PUT",
        action="ban",
        user_id=uid,
        json_body={"ban_duration": str(ban_duration or SUPABASE_BAN_DURATION)},
        timeout_s=timeout_s,
        client=client,
    )
    if resp.status_code in (200, 201, 204):
        return SupabaseAdminResult(
            action="ban",
            status="applied",
            user_id=uid,
            status_code=resp.status_code,
        )
    if resp.status_code == 404:
        logger.info(
            "[supabase_admin] ban target already absent in Supabase (404) user_id=%s",
            uid,
        )
        return SupabaseAdminResult(
            action="ban",
            status="not_found",
            user_id=uid,
            status_code=404,
        )
    logger.warning(
        "[supabase_admin] ban failed user_id=%s status=%s",
        uid,
        resp.status_code,
    )
    raise SupabaseAdminError(
        f"Supabase Admin API ban failed with HTTP {resp.status_code}",
        status_code=resp.status_code,
        retryable=_is_retryable_status(resp.status_code),
    )


async def unban_supabase_user(
    user_id: str,
    *,
    timeout_s: float = DEFAULT_SUPABASE_ADMIN_TIMEOUT_S,
    client: httpx.AsyncClient | None = None,
) -> SupabaseAdminResult:
    """Unban a Supabase user (``ban_duration="none"``) on member restore.

    No-op in ``local`` and ``oss`` auth modes.
    """
    uid = _require_user_id(user_id)
    if not is_supabase_admin_mode():
        return SupabaseAdminResult(action="unban", status="skipped", user_id=uid)

    resp = await _send_admin_request(
        method="PUT",
        action="unban",
        user_id=uid,
        json_body={"ban_duration": SUPABASE_UNBAN_DURATION},
        timeout_s=timeout_s,
        client=client,
    )
    if resp.status_code in (200, 201, 204):
        return SupabaseAdminResult(
            action="unban",
            status="applied",
            user_id=uid,
            status_code=resp.status_code,
        )
    logger.warning(
        "[supabase_admin] unban failed user_id=%s status=%s",
        uid,
        resp.status_code,
    )
    raise SupabaseAdminError(
        f"Supabase Admin API unban failed with HTTP {resp.status_code}",
        status_code=resp.status_code,
        retryable=_is_retryable_status(resp.status_code),
    )


async def delete_supabase_user(
    user_id: str,
    *,
    timeout_s: float = DEFAULT_SUPABASE_ADMIN_TIMEOUT_S,
    client: httpx.AsyncClient | None = None,
) -> SupabaseAdminResult:
    """Hard-delete a Supabase user via ``DELETE /auth/v1/admin/users/{uid}``.

    HTTP ``200``, ``204``, and ``404`` all count as converged (design §6.2 #6).
    No-op in ``local`` and ``oss`` auth modes.
    """
    uid = _require_user_id(user_id)
    if not is_supabase_admin_mode():
        return SupabaseAdminResult(action="delete", status="skipped", user_id=uid)

    resp = await _send_admin_request(
        method="DELETE",
        action="delete",
        user_id=uid,
        json_body=None,
        timeout_s=timeout_s,
        client=client,
    )
    if resp.status_code in (200, 204):
        return SupabaseAdminResult(
            action="delete",
            status="applied",
            user_id=uid,
            status_code=resp.status_code,
        )
    if resp.status_code == 404:
        logger.info(
            "[supabase_admin] delete target already absent in Supabase (404) user_id=%s",
            uid,
        )
        return SupabaseAdminResult(
            action="delete",
            status="not_found",
            user_id=uid,
            status_code=404,
        )
    logger.warning(
        "[supabase_admin] delete failed user_id=%s status=%s",
        uid,
        resp.status_code,
    )
    raise SupabaseAdminError(
        f"Supabase Admin API delete failed with HTTP {resp.status_code}",
        status_code=resp.status_code,
        retryable=_is_retryable_status(resp.status_code),
    )


__all__ = [
    "DEFAULT_SUPABASE_ADMIN_TIMEOUT_S",
    "SUPABASE_BAN_DURATION",
    "SUPABASE_UNBAN_DURATION",
    "SupabaseAdminAction",
    "SupabaseAdminConfigError",
    "SupabaseAdminError",
    "SupabaseAdminResult",
    "SupabaseAdminStatus",
    "ban_supabase_user",
    "delete_supabase_user",
    "is_supabase_admin_mode",
    "unban_supabase_user",
]
