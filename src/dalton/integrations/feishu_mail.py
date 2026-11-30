"""Feishu Mail v1 dual-identity clients (§3.2, §3.3, §4.1, §4.2, §4.3, §5.2).

Provides two strictly isolated clients:

1. ``FeishuPersonalMailClient``: personal OAuth client (``user_access_token``)
   with ``:user_mailbox_id`` permanently locked to ``"me"``. Exposes read-only
   mailbox operations plus ``get_send_status`` (send entry is intentionally
   withheld in Batch 2 Step 1). Token loading, serialized refresh, disconnect,
   and purge reuse Batch 1's unified contract in
   ``src.dalton.services.user_integrations_oauth`` /
   ``src.dalton.services.user_integrations_lifecycle``.
2. ``FeishuPublicMailboxClient``: app-identity read-only client
   (``tenant_access_token`` via ``get_credential_group("feishu_app")``) whose
   mailbox target is permanently locked to deployment configuration
   ``DALTON_FEISHU_PUBLIC_MAILBOX_ID``. Exposes only folder listing, message
   listing/reading, and attachment download URL lookup.

Every external HTTP call enforces ``assert_no_advisory_lock_held`` and never
embeds tokens, app secrets, or raw mail bodies in logs or exception messages.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import logging
from typing import Any, Protocol, runtime_checkable
from urllib.parse import quote

import httpx

from src.dalton.deployment_credentials.catalog import (
    FEISHU_APP_ID_KEY,
    FEISHU_APP_SECRET_KEY,
)
from src.dalton.deployment_credentials.snapshot import get_credential_group
from src.dalton.integrations.constants import FEISHU_MAIL_READONLY_SCOPES
from src.dalton.integrations.lock_guard import assert_no_advisory_lock_held
from src.dalton.integrations.oauth_clients import FeishuOAuthClientProtocol
from src.dalton.services.user_integrations_oauth import (
    FreshAccessToken,
    ensure_fresh_access_token,
)
from src.dalton.settings import get_feishu_public_mailbox_id

logger = logging.getLogger(__name__)

FEISHU_MAIL_V1_BASE = "https://open.feishu.cn/open-apis/mail/v1"
FEISHU_TENANT_ACCESS_TOKEN_URL = (
    "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
)
FEISHU_MAIL_PERSONAL_MAILBOX_ID = "me"
FEISHU_MAIL_SCOPE_DENIED_CODE = 1230002
FEISHU_TENANT_TOKEN_INVALID_CODES: frozenset[int] = frozenset(
    {99991661, 99991663, 99991668}
)

# Official Feishu Mail v1 per-recipient send_status codes (§5.2)
FEISHU_SEND_STATUS_MAP: Mapping[int, tuple[str, str]] = {
    1: ("sending", "正在投递"),
    2: ("retrying", "失败重试"),
    3: ("bounced", "退信"),
    4: ("delivered", "投递成功"),
    5: ("pending_approval", "待审批"),
    6: ("approval_rejected", "审批拒绝"),
}

_DEFAULT_TIMEOUT = httpx.Timeout(connect=5.0, read=20.0, write=10.0, pool=5.0)
_TENANT_TOKEN_TIMEOUT = httpx.Timeout(connect=5.0, read=10.0, write=10.0, pool=5.0)
_MIN_PAGE_SIZE = 1
_MAX_PAGE_SIZE = 20


class FeishuMailAPIError(RuntimeError):
    """Error returned by Feishu Mail v1 or tenant-token API (never embeds secrets)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code

    @property
    def is_scope_denied(self) -> bool:
        """Return True when Feishu rejected access due to mailbox data-scope restrictions."""
        return self.status_code == 403 or self.code == FEISHU_MAIL_SCOPE_DENIED_CODE

    @property
    def is_token_invalid(self) -> bool:
        """Return True when Feishu rejected the bearer token as expired or invalid."""
        return self.status_code == 401 or (
            self.code is not None and self.code in FEISHU_TENANT_TOKEN_INVALID_CODES
        )


class FeishuPublicMailboxNotConfiguredError(RuntimeError):
    """Raised when ``DALTON_FEISHU_PUBLIC_MAILBOX_ID`` is missing or invalid."""


class FeishuAppCredentialsNotReadyError(RuntimeError):
    """Raised when ``feishu_app`` deployment credentials are not configured."""


@dataclass(frozen=True, slots=True)
class TenantAccessToken:
    """Short-lived Feishu app-identity ``tenant_access_token`` (hidden from repr)."""

    access_token: str = field(repr=False)
    expires_at: datetime
    expire_seconds: int
    app_id: str

    def remaining_seconds(self, now: datetime | None = None) -> float:
        ref = now if now is not None else datetime.now(UTC)
        return (self.expires_at - ref).total_seconds()


def _validate_path_segment(value: str, *, field_name: str) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        raise ValueError(f"{field_name} is required")
    if any(ch in cleaned for ch in ("/", "\\", "?", "#", "\r", "\n")) or ".." in cleaned:
        raise ValueError(f"{field_name} contains disallowed path characters")
    return cleaned


def _validate_public_mailbox_id(mailbox_id: str) -> str:
    cleaned = str(mailbox_id or "").strip()
    if not cleaned:
        raise FeishuPublicMailboxNotConfiguredError(
            "DALTON_FEISHU_PUBLIC_MAILBOX_ID is not configured."
        )
    if (
        cleaned.lower() == FEISHU_MAIL_PERSONAL_MAILBOX_ID
        or any(ch in cleaned for ch in ("/", "\\", "?", "#", "\r", "\n"))
        or any(ch.isspace() for ch in cleaned)
        or ".." in cleaned
        or "@" not in cleaned
    ):
        raise FeishuPublicMailboxNotConfiguredError(
            "DALTON_FEISHU_PUBLIC_MAILBOX_ID must be a valid public mailbox email address."
        )
    return cleaned


def decode_feishu_raw_eml(raw_b64url: str) -> bytes:
    """Decode Feishu Mail v1 Base64URL ``raw`` field into raw ``.eml`` bytes (§3.2(3))."""
    cleaned = "".join(str(raw_b64url or "").split())
    if not cleaned:
        return b""
    pad_len = (-len(cleaned)) % 4
    padded = cleaned + ("=" * pad_len)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise ValueError("Invalid Base64URL raw mail payload") from exc


def _parse_internal_date_ms(raw_value: Any) -> int | None:
    if raw_value is None or raw_value == "":
        return None
    try:
        val = int(str(raw_value).strip())
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    # Feishu returns milliseconds since epoch (13 digits); normalize seconds if 10 digits.
    return val * 1000 if val < 10_000_000_000 else val


def normalize_feishu_folder(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize one Feishu Mail v1 folder item."""
    return {
        "id": str(raw.get("id") or ""),
        "name": str(raw.get("name") or ""),
        "parent_folder_id": str(raw.get("parent_folder_id") or "") or None,
        "folder_type": raw.get("folder_type"),
        "unread_message_count": int(raw.get("unread_message_count") or 0),
        "unread_thread_count": int(raw.get("unread_thread_count") or 0),
    }


def normalize_feishu_message(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize one Feishu Mail v1 message detail object."""
    msg = raw.get("message") if isinstance(raw.get("message"), Mapping) else raw
    raw_b64 = msg.get("raw")
    raw_str = str(raw_b64) if isinstance(raw_b64, str) and raw_b64.strip() else None
    internal_date_ms = _parse_internal_date_ms(msg.get("internal_date"))
    attachments_raw = msg.get("attachments")
    attachments: list[dict[str, Any]] = []
    if isinstance(attachments_raw, list):
        for att in attachments_raw:
            if not isinstance(att, Mapping):
                continue
            attachments.append(
                {
                    "id": str(att.get("id") or ""),
                    "filename": str(att.get("filename") or ""),
                    "body": att.get("body"),
                    "cid": str(att.get("cid") or "") or None,
                    "is_large": bool(att.get("is_large", False)),
                    "attachment_type": att.get("attachment_type"),
                }
            )
    return {
        "message_id": str(msg.get("message_id") or ""),
        "thread_id": str(msg.get("thread_id") or "") or None,
        "folder_id": str(msg.get("folder_id") or "") or None,
        "smtp_message_id": str(msg.get("smtp_message_id") or "") or None,
        "subject": str(msg.get("subject") or ""),
        "head_from": dict(msg["head_from"]) if isinstance(msg.get("head_from"), Mapping) else None,
        "to": [dict(x) for x in (msg.get("to") or []) if isinstance(x, Mapping)],
        "cc": [dict(x) for x in (msg.get("cc") or []) if isinstance(x, Mapping)],
        "bcc": [dict(x) for x in (msg.get("bcc") or []) if isinstance(x, Mapping)],
        "internal_date_ms": internal_date_ms,
        "body_html": str(msg.get("body_html") or "") or None,
        "body_plain_text": str(msg.get("body_plain_text") or "") or None,
        "raw": raw_str,
        "attachments": attachments,
    }


def normalize_feishu_send_status(
    raw: Mapping[str, Any],
    *,
    message_id: str,
) -> dict[str, Any]:
    """Normalize Feishu Mail v1 ``send_status`` response into per-recipient entries (§5.2).

    Follows Feishu's official Mail v1 SDK response shape (``data.details[]`` with
    object-form ``recipient: {"mail_address": ..., "name": ..., "user_id": ...}``)
    while retaining fallback parsing for flat legacy shapes.
    """
    raw_items = raw.get("details")
    if not isinstance(raw_items, list):
        raw_items = raw.get("send_status_list")
    if not isinstance(raw_items, list):
        raw_items = raw.get("items")
    if not isinstance(raw_items, list):
        raw_items = []

    recipients: list[dict[str, Any]] = []
    has_bounce_or_reject = False
    for entry in raw_items:
        if not isinstance(entry, Mapping):
            continue
        raw_code = entry.get("status")
        if raw_code is None:
            raw_code = entry.get("send_status")
        status_code: int | None = None
        if raw_code is not None:
            try:
                status_code = int(raw_code)
            except (TypeError, ValueError):
                status_code = None
        status_key, status_label = (
            FEISHU_SEND_STATUS_MAP.get(status_code, ("unknown", "未知状态"))
            if status_code is not None
            else ("unknown", "未知状态")
        )
        if status_code in (3, 6):
            has_bounce_or_reject = True

        recipient_obj = entry.get("recipient")
        if isinstance(recipient_obj, Mapping):
            mail_address = str(
                recipient_obj.get("mail_address")
                or recipient_obj.get("email")
                or entry.get("mail_address")
                or entry.get("email")
                or ""
            ).strip()
            user_id = (
                str(recipient_obj.get("user_id") or entry.get("user_id") or "").strip()
                or None
            )
            recipient_name = str(recipient_obj.get("name") or "").strip() or None
        else:
            mail_address = str(
                entry.get("mail_address")
                or (recipient_obj if isinstance(recipient_obj, str) else "")
                or entry.get("email")
                or ""
            ).strip()
            user_id = str(entry.get("user_id") or "").strip() or None
            recipient_name = str(entry.get("name") or "").strip() or None

        rec: dict[str, Any] = {
            "mail_address": mail_address,
            "user_id": user_id,
            "status_code": status_code,
            "status": status_key,
            "status_label": status_label,
        }
        if recipient_name is not None:
            rec["name"] = recipient_name
        recipients.append(rec)
    return {
        "message_id": message_id,
        "recipients": recipients,
        "has_bounce_or_reject": has_bounce_or_reject,
    }


def _clamp_page_size(page_size: int) -> int:
    try:
        val = int(page_size)
    except (TypeError, ValueError):
        val = _MAX_PAGE_SIZE
    return max(_MIN_PAGE_SIZE, min(val, _MAX_PAGE_SIZE))


async def _feishu_mail_http_request(
    *,
    method: str,
    url: str,
    access_token: str,
    operation: str,
    timeout: httpx.Timeout,
    params: Sequence[tuple[str, str]] | Mapping[str, Any] | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    assert_no_advisory_lock_held(f"feishu_mail.{operation}")
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json; charset=utf-8",
    }
    try:
        if http_client is not None:
            resp = await http_client.request(
                method,
                url,
                headers=headers,
                params=params,
                timeout=timeout,
            )
        else:
            async with httpx.AsyncClient(timeout=timeout) as owned:
                resp = await owned.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                )
    except httpx.HTTPError as exc:
        raise FeishuMailAPIError(
            f"Failed to contact Feishu Mail API ({type(exc).__name__})."
        ) from None

    try:
        payload = resp.json()
    except ValueError:
        raise FeishuMailAPIError(
            f"Feishu Mail API returned non-JSON HTTP {resp.status_code}.",
            status_code=resp.status_code,
        ) from None

    raw_code = payload.get("code") if isinstance(payload, Mapping) else None
    code_int: int | None = None
    if raw_code is not None:
        try:
            code_int = int(raw_code)
        except (TypeError, ValueError):
            code_int = None

    if resp.status_code >= 400 or (code_int is not None and code_int != 0):
        code_part = f" code={code_int}" if code_int is not None else ""
        raise FeishuMailAPIError(
            f"Feishu Mail API error (op={operation} status={resp.status_code}{code_part})",
            status_code=resp.status_code,
            code=code_int,
        )

    data = payload.get("data") if isinstance(payload, Mapping) else {}
    return dict(data) if isinstance(data, Mapping) else {}


# ---------------------------------------------------------------------------
# 1. Personal OAuth Mail Client (user_mailbox_id permanently locked to "me")
# ---------------------------------------------------------------------------


@runtime_checkable
class FeishuPersonalMailClientProtocol(Protocol):
    """Injectable protocol for personal Feishu Mail v1 client (``user_mailbox_id='me'``)."""

    async def list_folders(
        self,
        *,
        access_token: str,
        folder_type: int | None = None,
    ) -> list[dict[str, Any]]: ...

    async def list_messages(
        self,
        *,
        access_token: str,
        folder_id: str | None = None,
        only_unread: bool = False,
        page_size: int = 20,
        page_token: str | None = None,
    ) -> dict[str, Any]: ...

    async def get_message(
        self,
        *,
        access_token: str,
        message_id: str,
    ) -> dict[str, Any]: ...

    async def get_attachment_download_urls(
        self,
        *,
        access_token: str,
        message_id: str,
        attachment_ids: Sequence[str],
    ) -> list[dict[str, Any]]: ...

    async def get_send_status(
        self,
        *,
        access_token: str,
        message_id: str,
    ) -> dict[str, Any]: ...


class FeishuPersonalMailClient:
    """Async Feishu Mail v1 personal OAuth client locked to ``user_mailbox_id='me'``.

    Exposes read-only operations plus ``get_send_status`` (§3.2, §5.2).
    Message sending is intentionally not exposed in Batch 2 Step 1.
    """

    def __init__(
        self,
        *,
        base_url: str = FEISHU_MAIL_V1_BASE,
        timeout: httpx.Timeout = _DEFAULT_TIMEOUT,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._http_client = http_client

    def _mailbox_url(self, suffix: str) -> str:
        return f"{self._base_url}/user_mailboxes/{FEISHU_MAIL_PERSONAL_MAILBOX_ID}{suffix}"

    async def list_folders(
        self,
        *,
        access_token: str,
        folder_type: int | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if folder_type is not None:
            params["folder_type"] = int(folder_type)
        data = await _feishu_mail_http_request(
            method="GET",
            url=self._mailbox_url("/folders"),
            access_token=access_token,
            operation="personal.list_folders",
            timeout=self._timeout,
            params=params or None,
            http_client=self._http_client,
        )
        items = data.get("items") or []
        return [
            normalize_feishu_folder(item)
            for item in items
            if isinstance(item, Mapping)
        ]

    async def list_messages(
        self,
        *,
        access_token: str,
        folder_id: str | None = None,
        only_unread: bool = False,
        page_size: int = 20,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "page_size": _clamp_page_size(page_size),
            "only_unread": "true" if only_unread else "false",
        }
        if folder_id and str(folder_id).strip():
            params["folder_id"] = str(folder_id).strip()
        if page_token and str(page_token).strip():
            params["page_token"] = str(page_token).strip()
        data = await _feishu_mail_http_request(
            method="GET",
            url=self._mailbox_url("/messages"),
            access_token=access_token,
            operation="personal.list_messages",
            timeout=self._timeout,
            params=params,
            http_client=self._http_client,
        )
        raw_items = data.get("items") or []
        items = [str(x).strip() for x in raw_items if str(x).strip()]
        next_token = str(data.get("page_token") or "").strip() or None
        has_more = bool(data.get("has_more")) and bool(next_token)
        return {
            "items": items,
            "has_more": has_more,
            "page_token": next_token,
        }

    async def get_message(
        self,
        *,
        access_token: str,
        message_id: str,
    ) -> dict[str, Any]:
        safe_id = _validate_path_segment(message_id, field_name="message_id")
        data = await _feishu_mail_http_request(
            method="GET",
            url=self._mailbox_url(f"/messages/{quote(safe_id, safe='')}"),
            access_token=access_token,
            operation="personal.get_message",
            timeout=self._timeout,
            http_client=self._http_client,
        )
        return normalize_feishu_message(data)

    async def get_attachment_download_urls(
        self,
        *,
        access_token: str,
        message_id: str,
        attachment_ids: Sequence[str],
    ) -> list[dict[str, Any]]:
        safe_id = _validate_path_segment(message_id, field_name="message_id")
        cleaned_ids = [str(aid).strip() for aid in attachment_ids if str(aid).strip()]
        if not cleaned_ids:
            return []
        params = [("attachment_ids", aid) for aid in cleaned_ids]
        data = await _feishu_mail_http_request(
            method="GET",
            url=self._mailbox_url(
                f"/messages/{quote(safe_id, safe='')}/attachments/download_url"
            ),
            access_token=access_token,
            operation="personal.get_attachment_download_urls",
            timeout=self._timeout,
            params=params,
            http_client=self._http_client,
        )
        urls = data.get("download_urls") or []
        return [
            {
                "attachment_id": str(item.get("attachment_id") or ""),
                "download_url": str(item.get("download_url") or ""),
            }
            for item in urls
            if isinstance(item, Mapping)
        ]

    async def get_send_status(
        self,
        *,
        access_token: str,
        message_id: str,
    ) -> dict[str, Any]:
        safe_id = _validate_path_segment(message_id, field_name="message_id")
        data = await _feishu_mail_http_request(
            method="GET",
            url=self._mailbox_url(f"/messages/{quote(safe_id, safe='')}/send_status"),
            access_token=access_token,
            operation="personal.get_send_status",
            timeout=self._timeout,
            http_client=self._http_client,
        )
        return normalize_feishu_send_status(data, message_id=safe_id)


async def get_personal_feishu_mail_token(
    user_id: str,
    *,
    min_remaining_seconds: int = 600,
    force_refresh: bool = False,
    feishu_client: FeishuOAuthClientProtocol | None = None,
) -> FreshAccessToken:
    """Obtain a fresh personal Feishu Mail ``user_access_token`` via Batch 1's unified OAuth contract."""
    return await ensure_fresh_access_token(
        user_id,
        "feishu",
        "mail",
        required_scopes=FEISHU_MAIL_READONLY_SCOPES,
        min_remaining_seconds=min_remaining_seconds,
        force_refresh=force_refresh,
        feishu_client=feishu_client,
    )


# ---------------------------------------------------------------------------
# 2. Public Mailbox App-Identity Read-Only Client (DALTON_FEISHU_PUBLIC_MAILBOX_ID)
# ---------------------------------------------------------------------------


@runtime_checkable
class FeishuPublicMailboxClientProtocol(Protocol):
    """Injectable protocol for app-identity read-only Feishu Public Mailbox client."""

    @property
    def mailbox_id(self) -> str: ...

    async def get_tenant_access_token(
        self,
        *,
        min_remaining_seconds: int = 300,
        force_refresh: bool = False,
    ) -> TenantAccessToken: ...

    async def list_folders(
        self,
        *,
        folder_type: int | None = None,
        tenant_access_token: str | None = None,
    ) -> list[dict[str, Any]]: ...

    async def list_messages(
        self,
        *,
        folder_id: str | None = None,
        only_unread: bool = False,
        page_size: int = 20,
        page_token: str | None = None,
        tenant_access_token: str | None = None,
    ) -> dict[str, Any]: ...

    async def get_message(
        self,
        *,
        message_id: str,
        tenant_access_token: str | None = None,
    ) -> dict[str, Any]: ...

    async def get_attachment_download_urls(
        self,
        *,
        message_id: str,
        attachment_ids: Sequence[str],
        tenant_access_token: str | None = None,
    ) -> list[dict[str, Any]]: ...


class FeishuPublicMailboxClient:
    """App-identity read-only client locked to ``DALTON_FEISHU_PUBLIC_MAILBOX_ID`` (§3.2(2)).

    Reads app credentials exclusively via ``get_credential_group("feishu_app")``
    (§4.3) and tracks real ``tenant_access_token`` remaining lifetime (§4.1(2)).
    Exposes only read-only folder, message, and attachment download URL methods.
    """

    def __init__(
        self,
        *,
        base_url: str = FEISHU_MAIL_V1_BASE,
        tenant_token_url: str = FEISHU_TENANT_ACCESS_TOKEN_URL,
        timeout: httpx.Timeout = _DEFAULT_TIMEOUT,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._tenant_token_url = tenant_token_url
        self._timeout = timeout
        self._http_client = http_client
        self._token_lock = asyncio.Lock()
        self._cached_token: TenantAccessToken | None = None

    @property
    def mailbox_id(self) -> str:
        """Return the deployment-configured public mailbox ID (read-only env config)."""
        return _validate_public_mailbox_id(get_feishu_public_mailbox_id())

    def _mailbox_url(self, suffix: str) -> str:
        encoded_mailbox = quote(self.mailbox_id, safe="")
        return f"{self._base_url}/user_mailboxes/{encoded_mailbox}{suffix}"

    def _load_app_credentials(self) -> tuple[str, str]:
        group = get_credential_group("feishu_app")
        app_id = str(group.values.get(FEISHU_APP_ID_KEY) or "").strip()
        app_secret = str(group.values.get(FEISHU_APP_SECRET_KEY) or "").strip()
        if not group.ready or not app_id or not app_secret:
            raise FeishuAppCredentialsNotReadyError(
                "Feishu app credentials (DALTON_FEISHU_APP_ID / DALTON_FEISHU_APP_SECRET) are not configured."
            )
        return app_id, app_secret

    async def get_tenant_access_token(
        self,
        *,
        min_remaining_seconds: int = 300,
        force_refresh: bool = False,
    ) -> TenantAccessToken:
        """Obtain a ``tenant_access_token`` honoring Feishu's returned remaining lifetime (§4.1(2))."""
        app_id, app_secret = self._load_app_credentials()
        now = datetime.now(UTC)
        cached = self._cached_token
        if (
            not force_refresh
            and cached is not None
            and cached.app_id == app_id
            and cached.remaining_seconds(now) >= float(min_remaining_seconds)
        ):
            return cached

        async with self._token_lock:
            now = datetime.now(UTC)
            cached = self._cached_token
            if (
                not force_refresh
                and cached is not None
                and cached.app_id == app_id
                and cached.remaining_seconds(now) >= float(min_remaining_seconds)
            ):
                return cached

            assert_no_advisory_lock_held("feishu_mail.tenant_access_token")
            body = {"app_id": app_id, "app_secret": app_secret}
            headers = {"Content-Type": "application/json; charset=utf-8"}
            try:
                if self._http_client is not None:
                    resp = await self._http_client.post(
                        self._tenant_token_url,
                        json=body,
                        headers=headers,
                        timeout=_TENANT_TOKEN_TIMEOUT,
                    )
                else:
                    async with httpx.AsyncClient(timeout=_TENANT_TOKEN_TIMEOUT) as owned:
                        resp = await owned.post(
                            self._tenant_token_url,
                            json=body,
                            headers=headers,
                        )
            except httpx.HTTPError as exc:
                raise FeishuMailAPIError(
                    f"Failed to fetch Feishu tenant_access_token ({type(exc).__name__})."
                ) from None

            try:
                payload = resp.json()
            except ValueError:
                raise FeishuMailAPIError(
                    f"Feishu tenant_access_token returned non-JSON HTTP {resp.status_code}.",
                    status_code=resp.status_code,
                ) from None

            raw_code = payload.get("code") if isinstance(payload, Mapping) else None
            code_int: int | None = None
            if raw_code is not None:
                try:
                    code_int = int(raw_code)
                except (TypeError, ValueError):
                    code_int = None

            if resp.status_code >= 400 or (code_int is not None and code_int != 0):
                code_part = f" code={code_int}" if code_int is not None else ""
                raise FeishuMailAPIError(
                    f"Feishu API error (op=tenant_access_token status={resp.status_code}{code_part})",
                    status_code=resp.status_code,
                    code=code_int,
                )

            token_str = str(payload.get("tenant_access_token") or "").strip()
            if not token_str:
                raise FeishuMailAPIError(
                    "Feishu tenant_access_token response missing token.",
                    status_code=resp.status_code,
                )
            try:
                expire_s = max(1, int(payload.get("expire") or 0))
            except (TypeError, ValueError):
                expire_s = 7200
            fetched_at = datetime.now(UTC)
            fresh = TenantAccessToken(
                access_token=token_str,
                expires_at=fetched_at + timedelta(seconds=expire_s),
                expire_seconds=expire_s,
                app_id=app_id,
            )
            self._cached_token = fresh
            return fresh

    async def _request_readonly(
        self,
        *,
        suffix: str,
        operation: str,
        params: Sequence[tuple[str, str]] | Mapping[str, Any] | None = None,
        tenant_access_token: str | None = None,
    ) -> dict[str, Any]:
        url = self._mailbox_url(suffix)
        explicit_token = (
            tenant_access_token.strip()
            if isinstance(tenant_access_token, str) and tenant_access_token.strip()
            else None
        )
        token = (
            explicit_token
            if explicit_token is not None
            else (await self.get_tenant_access_token()).access_token
        )
        try:
            return await _feishu_mail_http_request(
                method="GET",
                url=url,
                access_token=token,
                operation=f"public.{operation}",
                timeout=self._timeout,
                params=params,
                http_client=self._http_client,
            )
        except FeishuMailAPIError as exc:
            if explicit_token is None and exc.is_token_invalid:
                refreshed = await self.get_tenant_access_token(force_refresh=True)
                return await _feishu_mail_http_request(
                    method="GET",
                    url=url,
                    access_token=refreshed.access_token,
                    operation=f"public.{operation}",
                    timeout=self._timeout,
                    params=params,
                    http_client=self._http_client,
                )
            raise

    async def list_folders(
        self,
        *,
        folder_type: int | None = None,
        tenant_access_token: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if folder_type is not None:
            params["folder_type"] = int(folder_type)
        data = await self._request_readonly(
            suffix="/folders",
            operation="list_folders",
            params=params or None,
            tenant_access_token=tenant_access_token,
        )
        items = data.get("items") or []
        return [
            normalize_feishu_folder(item)
            for item in items
            if isinstance(item, Mapping)
        ]

    async def list_messages(
        self,
        *,
        folder_id: str | None = None,
        only_unread: bool = False,
        page_size: int = 20,
        page_token: str | None = None,
        tenant_access_token: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "page_size": _clamp_page_size(page_size),
            "only_unread": "true" if only_unread else "false",
        }
        if folder_id and str(folder_id).strip():
            params["folder_id"] = str(folder_id).strip()
        if page_token and str(page_token).strip():
            params["page_token"] = str(page_token).strip()
        data = await self._request_readonly(
            suffix="/messages",
            operation="list_messages",
            params=params,
            tenant_access_token=tenant_access_token,
        )
        raw_items = data.get("items") or []
        items = [str(x).strip() for x in raw_items if str(x).strip()]
        next_token = str(data.get("page_token") or "").strip() or None
        has_more = bool(data.get("has_more")) and bool(next_token)
        return {
            "items": items,
            "has_more": has_more,
            "page_token": next_token,
        }

    async def get_message(
        self,
        *,
        message_id: str,
        tenant_access_token: str | None = None,
    ) -> dict[str, Any]:
        safe_id = _validate_path_segment(message_id, field_name="message_id")
        data = await self._request_readonly(
            suffix=f"/messages/{quote(safe_id, safe='')}",
            operation="get_message",
            tenant_access_token=tenant_access_token,
        )
        return normalize_feishu_message(data)

    async def get_attachment_download_urls(
        self,
        *,
        message_id: str,
        attachment_ids: Sequence[str],
        tenant_access_token: str | None = None,
    ) -> list[dict[str, Any]]:
        safe_id = _validate_path_segment(message_id, field_name="message_id")
        cleaned_ids = [str(aid).strip() for aid in attachment_ids if str(aid).strip()]
        if not cleaned_ids:
            return []
        params = [("attachment_ids", aid) for aid in cleaned_ids]
        data = await self._request_readonly(
            suffix=f"/messages/{quote(safe_id, safe='')}/attachments/download_url",
            operation="get_attachment_download_urls",
            params=params,
            tenant_access_token=tenant_access_token,
        )
        urls = data.get("download_urls") or []
        return [
            {
                "attachment_id": str(item.get("attachment_id") or ""),
                "download_url": str(item.get("download_url") or ""),
            }
            for item in urls
            if isinstance(item, Mapping)
        ]


_default_personal_mail_client: FeishuPersonalMailClientProtocol | None = None
_default_public_mailbox_client: FeishuPublicMailboxClientProtocol | None = None


def get_feishu_personal_mail_client() -> FeishuPersonalMailClientProtocol:
    global _default_personal_mail_client
    if _default_personal_mail_client is None:
        _default_personal_mail_client = FeishuPersonalMailClient()
    return _default_personal_mail_client


def get_feishu_public_mailbox_client() -> FeishuPublicMailboxClientProtocol:
    global _default_public_mailbox_client
    if _default_public_mailbox_client is None:
        _default_public_mailbox_client = FeishuPublicMailboxClient()
    return _default_public_mailbox_client


__all__ = [
    "FEISHU_MAIL_PERSONAL_MAILBOX_ID",
    "FEISHU_MAIL_SCOPE_DENIED_CODE",
    "FEISHU_MAIL_V1_BASE",
    "FEISHU_SEND_STATUS_MAP",
    "FEISHU_TENANT_ACCESS_TOKEN_URL",
    "FEISHU_TENANT_TOKEN_INVALID_CODES",
    "FeishuAppCredentialsNotReadyError",
    "FeishuMailAPIError",
    "FeishuPersonalMailClient",
    "FeishuPersonalMailClientProtocol",
    "FeishuPublicMailboxClient",
    "FeishuPublicMailboxClientProtocol",
    "FeishuPublicMailboxNotConfiguredError",
    "TenantAccessToken",
    "decode_feishu_raw_eml",
    "get_feishu_personal_mail_client",
    "get_feishu_public_mailbox_client",
    "get_personal_feishu_mail_token",
    "normalize_feishu_folder",
    "normalize_feishu_message",
    "normalize_feishu_send_status",
]
