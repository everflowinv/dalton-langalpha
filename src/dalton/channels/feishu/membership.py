"""Feishu group membership check through the Feishu OpenAPI (tenant token, chat members).

Moved from ``src/dalton/services/report_delivery.py``; only the Feishu card
sender calls it. Routing it through the channel gateway is a later step.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

import httpx

from src.dalton.database.channel_gateway import get_feishu_open_id_for_user
from src.dalton.deployment_credentials import resolve_feishu_app_credentials

logger = logging.getLogger(__name__)

_FEISHU_TENANT_TOKEN_URL = (
    "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
)
_FEISHU_CHAT_MEMBERS_URL = (
    "https://open.feishu.cn/open-apis/im/v1/chats/{chat_id}/members"
)
_FEISHU_HTTP_TIMEOUT_S = 10.0
_FEISHU_MAX_MEMBER_PAGES = 200
_FEISHU_TOKEN_REFRESH_MARGIN_S = 300

# Process-local cache of Feishu tenant_access_token keyed by (app_id, secret_digest) -> (token, expires_at_mono)
_FEISHU_TENANT_TOKEN_CACHE: dict[tuple[str, str], tuple[str, float]] = {}

_FEISHU_CHAT_ID_RE = re.compile(r"^oc_[A-Za-z0-9_-]+$")
_FEISHU_USER_ID_RE = re.compile(r"^ou_[A-Za-z0-9_-]+$")


def clear_feishu_tenant_token_cache() -> None:
    """Clear the process-local Feishu tenant token cache (mainly for tests)."""
    _FEISHU_TENANT_TOKEN_CACHE.clear()


async def _get_feishu_tenant_token(
    client: Any,
    app_id: str,
    app_secret: str,
    *,
    use_cache: bool = True,
) -> tuple[str | None, str | None, str | None]:
    """Return ``(token, status_code, error_message)`` using an expiry-aware cache."""
    secret_digest = hashlib.sha256(app_secret.encode("utf-8")).hexdigest()[:16]
    cache_key = (app_id, secret_digest)
    now_mono = time.monotonic()
    if use_cache:
        cached = _FEISHU_TENANT_TOKEN_CACHE.get(cache_key)
        if cached is not None and cached[1] > now_mono:
            return cached[0], None, None

    tok_resp = await client.post(
        _FEISHU_TENANT_TOKEN_URL,
        json={"app_id": app_id, "app_secret": app_secret},
    )
    if tok_resp.status_code != 200:
        return None, "token_failed", f"飞书获取访问令牌失败（HTTP {tok_resp.status_code}）"
    tok_data = tok_resp.json()
    if tok_data.get("code") != 0 or not tok_data.get("tenant_access_token"):
        return None, "token_failed", "飞书获取访问令牌被拒，无法核对群成员资格"

    token = str(tok_data["tenant_access_token"])
    if use_cache:
        raw_expire = tok_data.get("expire")
        try:
            expire_s = int(raw_expire) if raw_expire is not None else 7200
        except (TypeError, ValueError):
            expire_s = 7200
        # Keep a 5-minute safety margin (or half the TTL when shorter than 600s).
        margin = _FEISHU_TOKEN_REFRESH_MARGIN_S if expire_s > 600 else max(0, expire_s // 2)
        ttl_s = max(0, expire_s - margin)
        if ttl_s > 0:
            _FEISHU_TENANT_TOKEN_CACHE[cache_key] = (token, time.monotonic() + ttl_s)
    return token, None, None


async def _resolve_feishu_app_credentials_dict() -> dict[str, str]:
    result = await resolve_feishu_app_credentials()
    if not result.ready:
        return {}
    return dict(result.values)


async def _verify_feishu_chat_member_detailed(
    chat_id: str,
    open_id: str,
    *,
    get_credentials_fn: Callable[[], Awaitable[dict[str, str]]] | None = None,
    http_client_factory: Callable[..., Any] | None = None,
    use_token_cache: bool | None = None,
) -> tuple[bool, str, str | None]:
    """Check Feishu chat membership and return ``(is_member, status_code, message)``.

    ``status_code`` distinguishes confirmed ``"not_member"`` from transient
    ``"check_unavailable"`` / ``"credentials_unavailable"`` failures.
    """
    cleaned_chat = str(chat_id or "").strip()
    cleaned_open_id = str(open_id or "").strip()
    if not _FEISHU_CHAT_ID_RE.fullmatch(cleaned_chat):
        return False, "invalid_chat_id", "飞书群 ID 非法"
    if not _FEISHU_USER_ID_RE.fullmatch(cleaned_open_id):
        return False, "missing_bound_feishu_open_id", "未绑定飞书账号（open_id 缺失），无法核对群成员资格"

    creds_fn = get_credentials_fn or _resolve_feishu_app_credentials_dict
    try:
        creds = await creds_fn()
    except Exception:
        logger.warning("[REPORT_DELIVERY] Feishu credentials lookup failed", exc_info=True)
        return False, "check_unavailable", "飞书应用凭据暂不可用，无法核对群成员资格"

    app_id = str((creds or {}).get("DALTON_FEISHU_APP_ID") or "").strip()
    app_secret = str((creds or {}).get("DALTON_FEISHU_APP_SECRET") or "").strip()
    if not app_id or not app_secret:
        return False, "check_unavailable", "飞书应用凭据未配置，无法核对群成员资格"

    eff_cache = (
        use_token_cache
        if use_token_cache is not None
        else (get_credentials_fn is None and http_client_factory is None)
    )
    client_factory = http_client_factory or httpx.AsyncClient
    try:
        async with client_factory(timeout=_FEISHU_HTTP_TIMEOUT_S) as client:
            tenant_token, tok_code, tok_err = await _get_feishu_tenant_token(
                client,
                app_id,
                app_secret,
                use_cache=eff_cache,
            )
            if not tenant_token:
                return False, tok_code or "check_unavailable", tok_err

            headers = {"Authorization": f"Bearer {tenant_token}"}
            page_token = ""
            seen_tokens: set[str] = set()
            for _ in range(_FEISHU_MAX_MEMBER_PAGES):
                params: dict[str, Any] = {
                    "member_id_type": "open_id",
                    "page_size": 100,
                }
                if page_token:
                    params["page_token"] = page_token
                mem_resp = await client.get(
                    _FEISHU_CHAT_MEMBERS_URL.format(chat_id=cleaned_chat),
                    headers=headers,
                    params=params,
                )
                if mem_resp.status_code != 200:
                    return False, "check_unavailable", f"飞书查询群成员失败（HTTP {mem_resp.status_code}）"
                mem_data = mem_resp.json()
                if mem_data.get("code") != 0:
                    return False, "check_unavailable", f"飞书查询群成员返回错误（code={mem_data.get('code')}）"
                data_obj = mem_data.get("data") or {}
                for item in data_obj.get("items") or []:
                    if isinstance(item, Mapping) and str(item.get("member_id") or "").strip() == cleaned_open_id:
                        return True, "member", None
                has_more = bool(data_obj.get("has_more"))
                next_token = str(data_obj.get("page_token") or "").strip()
                if not has_more or not next_token or next_token in seen_tokens:
                    break
                seen_tokens.add(next_token)
                page_token = next_token
            return False, "not_member", "你不是该飞书群成员，无法将其设为报告发送对象"
    except httpx.HTTPError:
        logger.warning("[REPORT_DELIVERY] Feishu chat member check HTTP error", exc_info=True)
        return False, "check_unavailable", "连接飞书开放平台失败，无法核对群成员资格"
    except Exception:
        logger.warning("[REPORT_DELIVERY] Feishu chat member check unexpected error", exc_info=True)
        return False, "check_unavailable", "核对飞书群成员资格失败"


async def verify_feishu_chat_member(
    chat_id: str,
    open_id: str,
    *,
    get_credentials_fn: Callable[[], Awaitable[dict[str, str]]] | None = None,
    http_client_factory: Callable[..., Any] | None = None,
    use_token_cache: bool | None = None,
) -> tuple[bool, str | None]:
    """Check via Feishu OpenAPI whether ``open_id`` belongs to ``chat_id``.

    Fails closed on missing credentials, network/HTTP error, or non-zero Feishu code.
    """
    ok, _status_code, msg = await _verify_feishu_chat_member_detailed(
        chat_id,
        open_id,
        get_credentials_fn=get_credentials_fn,
        http_client_factory=http_client_factory,
        use_token_cache=use_token_cache,
    )
    return ok, msg


_DEFAULT_VERIFY_FEISHU_CHAT_MEMBER = verify_feishu_chat_member


async def check_feishu_groups_bounded(
    feishu_items: Sequence[tuple[str, str]],
    caller_open_id: str,
    *,
    concurrency: int,
    total_timeout_s: float,
) -> dict[str, tuple[bool, str, str | None]]:
    """Verify ``(key, chat_id)`` groups concurrently with bounded concurrency and total timeout."""
    if not feishu_items:
        return {}

    sem = asyncio.Semaphore(max(1, int(concurrency)))
    results: dict[str, tuple[bool, str, str | None]] = {}

    async def _check_one(idx: str, ident: str) -> None:
        # A patched ``verify_feishu_chat_member`` (tests) replaces the detailed check.
        eff_fn = (
            verify_feishu_chat_member
            if verify_feishu_chat_member is not _DEFAULT_VERIFY_FEISHU_CHAT_MEMBER
            else None
        )
        async with sem:
            if eff_fn is not None:
                try:
                    ok, reason = await eff_fn(ident, caller_open_id)
                except Exception:
                    results[idx] = (False, "check_unavailable", "核对飞书群成员资格失败")
                    return
                if ok:
                    results[idx] = (True, "member", None)
                elif reason and any(
                    marker in reason
                    for marker in ("HTTP", "错误", "失败", "令牌", "凭据", "连接")
                ):
                    results[idx] = (False, "check_unavailable", reason)
                else:
                    results[idx] = (False, "not_member", reason or "你不是该飞书群成员，无法将其设为报告发送对象")
                return

            ok, status_code, msg = await _verify_feishu_chat_member_detailed(ident, caller_open_id)
            results[idx] = (ok, status_code, msg)

    tasks = [asyncio.create_task(_check_one(idx, b)) for idx, b in feishu_items]
    try:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=total_timeout_s)
    except asyncio.TimeoutError:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for idx, _ in feishu_items:
            results.setdefault(idx, (False, "check_timeout", "飞书群成员核对超时，请稍后重试或直接指定目标群再试"))
    return results


__all__ = [
    "check_feishu_groups_bounded",
    "clear_feishu_tenant_token_cache",
    "get_feishu_open_id_for_user",
    "verify_feishu_chat_member",
]
