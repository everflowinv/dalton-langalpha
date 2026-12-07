"""Account-level 403 ban / sustained 503 capacity classification, credential marking, and ops alerts."""

from __future__ import annotations

from collections.abc import Mapping
import asyncio
import hashlib
import json
import logging
import time
from typing import Any, Literal

import httpx

from src.dalton.capabilities import CapabilityId, has_capability
from src.dalton.credentials import try_resolve_credential_holder_id_async
from src.dalton.database import muse_tokens as muse_tokens_db
from src.dalton.database.provider_events import record_provider_event
from src.dalton.llm.antigravity_series import (
    ANTIGRAVITY_PROVIDER,
    MUSE_PROVIDER,
    parse_antigravity_series,
)
from src.dalton.settings import get_dalton_channel_gateway_url, get_internal_service_token
from src.llms.error_classification import iter_exception_chain
from src.server.database.encryption import get_encryption_key
from src.server.database.pool import get_db_connection
from src.utils.cache.redis_cache import get_cache_client

logger = logging.getLogger(__name__)

CAPACITY_UNAVAILABLE_REDIS_PREFIX = "dalton:capacity_unavailable"
CAPACITY_UNAVAILABLE_TTL_SECONDS = 600

OPS_ALERT_BAN_COOLDOWN_PREFIX = "dalton:ops_alert:cred_ban"
OPS_ALERT_CAPACITY_COOLDOWN_PREFIX = "dalton:ops_alert:cred_cap503"
OPS_ALERT_INFLIGHT_LEASE_SECONDS = 120
ACCOUNT_BAN_ALERT_COOLDOWN_SECONDS = 6 * 3600
CAPACITY_ALERT_COOLDOWN_SECONDS = 30 * 60

OPS_ALERT_TIMEOUT_SECONDS = 5.0
OPS_ALERT_DETAIL_MAX_CHARS = 600

_MUSE_BAN_STRUCTURED_CODE = "client_attestation_denied"
_ANTIGRAVITY_TOS_PHRASE = "disabled in this account for violation of terms of service"

_CAPACITY_EXHAUSTED_CODE = "model_capacity_exhausted"
_CAPACITY_EXHAUSTED_PHRASE = "no capacity available"

_PROVIDER_DISPLAY_LABELS: dict[str, str] = {
    "antigravity-oauth": "Google Antigravity",
    "muse-oauth": "Muse Code",
    "codex-oauth": "OpenAI Codex",
    "claude-oauth": "Anthropic Claude",
    "xai-oauth": "xAI Grok",
}

_REASON_FIXED_DESCRIPTIONS: dict[str, str] = {
    "client_attestation_denied": "上游拒绝当前客户端凭据校验（HTTP 403）",
    "tos_violation": "上游因违反服务条款停用该账号服务（HTTP 403）",
    "capacity_exhausted_503": "上游模型服务持续无可用容量（HTTP 503）",
}

_MARK_OAUTH_BAN_SQL = """
UPDATE user_oauth_tokens
   SET needs_reauth_at = NOW(),
       last_error_code = %s
 WHERE user_id = %s AND provider = %s
   AND left(encode(sha256(convert_to(pgp_sym_decrypt(access_token, %s), 'UTF8')), 'hex'), 16) = %s
"""

_MARK_MUSE_BAN_BY_DIGEST_SQL = """
UPDATE user_oauth_tokens
   SET account_id = 'muse-api-key:invalid',
       updated_at = NOW(),
       needs_reauth_at = NOW(),
       last_error_code = %s
 WHERE user_id = %s AND provider = 'muse-oauth'
   AND left(encode(sha256(convert_to(pgp_sym_decrypt(access_token, %s), 'UTF8')), 'hex'), 16) = %s
"""


def _layer_status_code(exc: BaseException) -> int | None:
    """Read structured HTTP status directly from ``exc`` or ``exc.response`` (never from prose)."""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    response = getattr(exc, "response", None)
    resp_status = getattr(response, "status_code", None) if response is not None else None
    if isinstance(resp_status, int) and not isinstance(resp_status, bool):
        return resp_status
    return None


def _extract_layer_body_dict(exc: BaseException) -> dict[str, Any] | None:
    """Read structured error body from ``exc.body`` or ``exc.response.json()`` (never from ``str(exc)``)."""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        return body
    if isinstance(body, str) and body.strip():
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    response = getattr(exc, "response", None)
    if response is not None:
        json_fn = getattr(response, "json", None)
        if callable(json_fn):
            try:
                parsed_resp = json_fn()
                if isinstance(parsed_resp, dict):
                    return parsed_resp
            except Exception:
                pass
    return None


def _extract_structured_codes(exc: BaseException, body: Mapping[str, Any] | None) -> list[str]:
    found: list[str] = []

    def _add(val: Any) -> None:
        if isinstance(val, str):
            norm = val.strip().lower()
            if norm and not norm.isdigit():
                found.append(norm)

    _add(getattr(exc, "code", None))
    if isinstance(body, Mapping):
        _add(body.get("code"))
        _add(body.get("reason"))
        err = body.get("error")
        if isinstance(err, Mapping):
            _add(err.get("code"))
            _add(err.get("reason"))
            details = err.get("details")
            if isinstance(details, list):
                for item in details:
                    if isinstance(item, Mapping):
                        _add(item.get("reason"))
                        _add(item.get("code"))
    return found


def _extract_layer_message_text(exc: BaseException, body: Mapping[str, Any] | None) -> str:
    parts: list[str] = [str(exc)]
    raw_body = getattr(exc, "body", None)
    if isinstance(raw_body, str) and raw_body:
        parts.append(raw_body)
    if isinstance(body, Mapping):
        for key in ("message", "error"):
            val = body.get(key)
            if isinstance(val, str) and val:
                parts.append(val)
        err = body.get("error")
        if isinstance(err, Mapping):
            msg = err.get("message")
            if isinstance(msg, str) and msg:
                parts.append(msg)
    return " ".join(parts).lower()


def classify_account_ban_403(exc: BaseException | None) -> str | None:
    """Classify a real production account-ban HTTP 403 from the same exception layer, else ``None``.

    Both the structured HTTP 403 status code and the ban signal must come from the
    same exception object in the chain:
    - Muse: structured error code ``client_attestation_denied`` (from ``exc.code`` /
      structured body, never parsed from ``str(exc)``).
    - Antigravity: message contains ``disabled in this account for violation of terms of service``.
    """
    if not isinstance(exc, BaseException):
        return None

    for current in iter_exception_chain(exc):
        if _layer_status_code(current) != 403:
            continue
        body = _extract_layer_body_dict(current)
        if _MUSE_BAN_STRUCTURED_CODE in _extract_structured_codes(current, body):
            return _MUSE_BAN_STRUCTURED_CODE
        if _ANTIGRAVITY_TOS_PHRASE in _extract_layer_message_text(current, body):
            return "tos_violation"

    return None


def is_capacity_exhausted_503(exc: BaseException | None) -> bool:
    """Return True when the same exception layer carries structured HTTP 503 and a capacity signal."""
    if not isinstance(exc, BaseException):
        return False

    for current in iter_exception_chain(exc):
        if _layer_status_code(current) != 503:
            continue
        body = _extract_layer_body_dict(current)
        if _CAPACITY_EXHAUSTED_CODE in _extract_structured_codes(current, body):
            return True
        if _CAPACITY_EXHAUSTED_PHRASE in _extract_layer_message_text(current, body):
            return True

    return False


async def _resolve_cred_user_async(user_id: str, *, cred_user_id: str = "") -> str:
    """Resolve credential holder user_id asynchronously without blocking the event loop."""
    explicit = str(cred_user_id or "").strip()
    if explicit:
        return explicit
    uid = str(user_id or "").strip()
    if not uid:
        return ""
    if uid == "platform":
        return "platform"
    try:
        resolved, _ = await try_resolve_credential_holder_id_async(uid)
        return str(resolved or uid).strip()
    except Exception:
        return uid


async def _invalidate_oauth_active_cache_async(cred_user: str) -> None:
    """Delete cached ``has_any_oauth_token`` entries for an already-resolved ``cred_user``."""
    try:
        cache = get_cache_client()
        if getattr(cache, "enabled", False) and getattr(cache, "client", None):
            await cache.client.delete(
                f"oauth_active:v2:{cred_user}",
                f"oauth_active:{cred_user}",
            )
    except Exception as exc:
        logger.debug(
            "[credential_health] oauth_active cache invalidation skipped: %s",
            type(exc).__name__,
        )


def _token_digest_16(raw_secret: str) -> str:
    cleaned = str(raw_secret or "").strip()
    if not cleaned:
        return ""
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]


def capacity_scope_target(provider: str, model_name: str) -> tuple[str, str]:
    """Return ``(scope_kind, target)`` for capacity cooldown and alert deduplication."""
    prov = str(provider or "").strip()
    model = str(model_name or "").strip()
    if prov == ANTIGRAVITY_PROVIDER and model:
        parsed = parse_antigravity_series(model)
        if parsed is None and not model.endswith("-oauth"):
            parsed = parse_antigravity_series(f"{model}-oauth")
        if parsed is not None:
            return ("series", parsed[0])
    return ("model", model or "unknown")


def capacity_unavailable_redis_key(
    *,
    cred_user_id: str,
    provider: str,
    model_name: str,
    credential_id: str = "",
) -> str | None:
    """Build the dedicated Redis key ``dalton:capacity_unavailable:*`` (never ``quota_exhausted``)."""
    cred_user = str(cred_user_id or "").strip()
    prov = str(provider or "").strip()
    model = str(model_name or "").strip()
    if not cred_user or not prov or not model:
        return None
    scope_kind, target = capacity_scope_target(prov, model)
    base = f"{CAPACITY_UNAVAILABLE_REDIS_PREFIX}:{cred_user}:{prov}:{scope_kind}:{target}"
    eff_cred_id = str(credential_id or "").strip()
    return f"{base}:{eff_cred_id}" if eff_cred_id else base


def _fixed_reason_description(reason_code: str) -> str:
    code = str(reason_code or "").strip()
    return _REASON_FIXED_DESCRIPTIONS.get(code, "上游模型服务返回不可用错误")


async def record_account_ban(
    *,
    user_id: str,
    provider: str,
    error_code: str,
    cred_user_id: str = "",
    token_digest: str = "",
    api_key: str = "",
    model_name: str = "",
) -> bool:
    """Mark ``user_oauth_tokens`` as needing re-auth only when the stored credential matches.

    Returns ``True`` only when a DB row was actually updated. Uses async credential-holder
    lookup (or caller-supplied ``cred_user_id``) and never performs synchronous DB calls.
    """
    uid = str(user_id or "").strip()
    prov = str(provider or "").strip()
    code = str(error_code or "").strip()
    if (not uid and not str(cred_user_id or "").strip()) or not prov or not code:
        return False

    cred_user = await _resolve_cred_user_async(uid, cred_user_id=cred_user_id)
    if not cred_user:
        return False

    key_clean = str(api_key or "").strip()
    digest_clean = str(token_digest or "").strip().lower()
    if not digest_clean and key_clean:
        digest_clean = _token_digest_16(key_clean)

    updated = False
    try:
        if prov == MUSE_PROVIDER and key_clean:
            updated = await muse_tokens_db.mark_muse_key_invalid_if_current(
                cred_user,
                key_clean,
                mark_needs_reauth=True,
                error_code=code,
            )
        else:
            if not digest_clean:
                logger.warning(
                    "[credential_health] record_account_ban skipped: missing token_digest (provider=%s)",
                    prov,
                )
                return False
            enc_key = get_encryption_key()
            sql = _MARK_MUSE_BAN_BY_DIGEST_SQL if prov == MUSE_PROVIDER else _MARK_OAUTH_BAN_SQL
            async with get_db_connection() as conn:
                async with conn.cursor() as cur:
                    if prov == MUSE_PROVIDER:
                        await cur.execute(sql, (code, cred_user, enc_key, digest_clean))
                    else:
                        await cur.execute(sql, (code, cred_user, prov, enc_key, digest_clean))
                    updated = cur.rowcount > 0
    except Exception as exc:
        logger.warning(
            "[credential_health] record_account_ban DB update failed (provider=%s, code=%s): %s",
            prov,
            code,
            type(exc).__name__,
        )
        return False

    if not updated:
        logger.warning(
            "[credential_health] record_account_ban matched 0 rows (stale credential or missing row; provider=%s, code=%s)",
            prov,
            code,
        )
        return False

    await _invalidate_oauth_active_cache_async(cred_user)

    await record_provider_event(
        provider=prov,
        kind="auth_failed",
        user_id=uid or cred_user,
        model_key=str(model_name or "").strip() or None,
        detail={
            "error_kind": "account_ban_403",
            "reason": code,
            "summary": _fixed_reason_description(code),
        },
        best_effort=True,
    )
    return True


async def record_capacity_unavailable(
    *,
    user_id: str,
    provider: str,
    model_name: str,
    cred_user_id: str = "",
    credential_id: str = "",
    ttl_seconds: int = CAPACITY_UNAVAILABLE_TTL_SECONDS,
) -> str | None:
    """Record a 10-minute short-term capacity cooldown in Redis under ``dalton:capacity_unavailable:*``."""
    cred_user = await _resolve_cred_user_async(user_id, cred_user_id=cred_user_id)
    key = capacity_unavailable_redis_key(
        cred_user_id=cred_user,
        provider=provider,
        model_name=model_name,
        credential_id=credential_id,
    )
    if not key:
        return None
    cache = get_cache_client()
    if not getattr(cache, "enabled", False) or not getattr(cache, "client", None):
        return None

    eff_ttl = max(1, int(ttl_seconds))
    now_ts = time.time()
    scope_kind, target = capacity_scope_target(provider, model_name)
    payload = {
        "reason": "capacity_exhausted_503",
        "provider": str(provider or "").strip(),
        "model": str(model_name or "").strip(),
        "scope_kind": scope_kind,
        "target": target,
        "recorded_at": now_ts,
        "expires_at": now_ts + eff_ttl,
    }
    try:
        await cache.client.set(
            key,
            json.dumps(payload, ensure_ascii=False),
            ex=eff_ttl,
        )
        return key
    except Exception as exc:
        logger.warning(
            "[credential_health] record_capacity_unavailable Redis write failed (key=%s): %s",
            key,
            type(exc).__name__,
        )
        return None


async def read_capacity_unavailable_cooldown(
    *,
    user_id: str,
    provider: str,
    model_name: str,
    cred_user_id: str = "",
    credential_id: str = "",
    now_ts: float | None = None,
    cache: Any = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Read active ``dalton:capacity_unavailable:*`` cooldown from Redis, failing open."""
    cred_user = await _resolve_cred_user_async(user_id, cred_user_id=cred_user_id)
    key = capacity_unavailable_redis_key(
        cred_user_id=cred_user,
        provider=provider,
        model_name=model_name,
        credential_id=credential_id,
    )
    if not key:
        return None, None
    eff_cache = cache if cache is not None else get_cache_client()
    if eff_cache is None:
        return key, None

    raw: Any = None
    try:
        cache_get = getattr(eff_cache, "get", None)
        if callable(cache_get):
            raw = await cache_get(key)
        elif getattr(eff_cache, "enabled", False) and getattr(eff_cache, "client", None) is not None:
            client_get = getattr(eff_cache.client, "get", None)
            if callable(client_get):
                raw = await client_get(key)
    except Exception as exc:
        logger.debug(
            "[credential_health] read_capacity_unavailable_cooldown failed (key=%s): %s",
            key,
            type(exc).__name__,
        )
        return key, None

    if raw is None:
        return key, None
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = json.loads(raw.decode("utf-8"))
        except Exception:
            return key, None
    elif isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return key, None
    if not isinstance(raw, Mapping):
        return key, None

    eff_now = time.time() if now_ts is None else float(now_ts)
    expires_at_raw = raw.get("expires_at")
    if isinstance(expires_at_raw, (int, float)) and float(expires_at_raw) <= eff_now:
        return key, None
    return key, dict(raw)


def _provider_display_label(provider: str) -> str:
    prov = str(provider or "").strip()
    if not prov:
        return "未知提供商"
    friendly = _PROVIDER_DISPLAY_LABELS.get(prov)
    return f"{friendly}（{prov}）" if friendly else prov


def format_model_unavailable_detail(
    *,
    kind: Literal["account_ban", "capacity_unavailable"],
    provider: str,
    model_name: str,
    reason_code: str,
    scope_target: str = "",
) -> str:
    """Render fixed Chinese ops-alert detail text (never includes upstream raw error text)."""
    prov_label = _provider_display_label(provider)
    model_label = str(model_name or "").strip() or "未知模型"
    reason_label = str(reason_code or "").strip() or "unknown"
    fixed_desc = _fixed_reason_description(reason_label)

    if kind == "account_ban":
        text = (
            f"订阅凭据失效（HTTP 403）"
            f"｜提供商：{prov_label}"
            f"｜模型：{model_label}"
            f"｜原因码：{reason_label}"
            f"｜说明：{fixed_desc}"
            f"｜处置：已将该凭据标记为需重新授权，请管理员前往「设置 → 模型服务」更换或重新连接账号。"
        )
    else:
        target_label = str(scope_target or "").strip() or capacity_scope_target(provider, model_label)[1]
        text = (
            f"订阅模型持续无容量（HTTP 503）"
            f"｜提供商：{prov_label}"
            f"｜模型：{model_label}（系列：{target_label}）"
            f"｜原因码：{reason_label}"
            f"｜说明：{fixed_desc}"
            f"｜处置：已标记短时不可用（10 分钟后自动恢复），请观察上游容量恢复情况。"
        )
    return text[:OPS_ALERT_DETAIL_MAX_CHARS]


async def send_model_unavailable_alert(
    *,
    kind: Literal["account_ban", "capacity_unavailable"],
    user_id: str,
    provider: str,
    model_name: str,
    reason_code: str,
    cred_user_id: str = "",
    credential_id: str = "",
    scope_target: str = "",
) -> bool:
    """Send a deduplicated Chinese ``model_unavailable`` ops alert via channel gateway.

    - Checks ``has_capability(CapabilityId.CHANNEL_GATEWAY)``; logs one WARNING and
      makes zero HTTP calls when disabled.
    - Acquires a short in-flight lease (``SET NX EX 120``) before calling the gateway,
      upgrades to the full cooldown TTL (6h ban / 30m capacity) after HTTP success, and
      deletes the lease key in ``finally`` on failure or task cancellation.
    - Uses fixed Chinese copy only (never includes upstream raw error text or credentials).
    - Timeout 5s; non-cancellation exceptions never propagate.
    """
    try:
        prov = str(provider or "").strip()
        model = str(model_name or "").strip()
        target = str(scope_target or "").strip() or capacity_scope_target(prov, model)[1]
        detail = format_model_unavailable_detail(
            kind=kind,
            provider=prov,
            model_name=model,
            reason_code=reason_code,
            scope_target=target,
        )

        if not has_capability(CapabilityId.CHANNEL_GATEWAY):
            logger.warning(
                "[credential_health] CHANNEL_GATEWAY unavailable; skip model_unavailable ops alert: %s",
                detail,
            )
            return False

        base_url = get_dalton_channel_gateway_url()
        if not base_url:
            logger.warning(
                "[credential_health] channel gateway URL empty; skip model_unavailable ops alert: %s",
                detail,
            )
            return False

        cred_user = (await _resolve_cred_user_async(user_id, cred_user_id=cred_user_id)) or "unknown"
        eff_cred_id = str(credential_id or "").strip() or "default"
        if kind == "account_ban":
            cooldown_key = f"{OPS_ALERT_BAN_COOLDOWN_PREFIX}:{cred_user}:{prov}:{eff_cred_id}"
            cooldown_ttl = ACCOUNT_BAN_ALERT_COOLDOWN_SECONDS
        else:
            cooldown_key = (
                f"{OPS_ALERT_CAPACITY_COOLDOWN_PREFIX}:{cred_user}:{prov}:{target}:{eff_cred_id}"
            )
            cooldown_ttl = CAPACITY_ALERT_COOLDOWN_SECONDS

        cache = get_cache_client()
        redis_client = (
            getattr(cache, "client", None) if getattr(cache, "enabled", False) else None
        )
        claimed_lease = False
        if redis_client is not None:
            try:
                claimed = await redis_client.set(
                    cooldown_key,
                    str(int(time.time())),
                    nx=True,
                    ex=OPS_ALERT_INFLIGHT_LEASE_SECONDS,
                )
            except Exception as exc:
                logger.warning(
                    "[credential_health] ops alert lease SET NX failed (key=%s): %s",
                    cooldown_key,
                    type(exc).__name__,
                )
            else:
                if not claimed:
                    return False
                claimed_lease = True

        token = get_internal_service_token()
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if token:
            headers["X-Service-Token"] = token

        sent_ok = False
        try:
            try:
                async with httpx.AsyncClient(timeout=OPS_ALERT_TIMEOUT_SECONDS) as client:
                    resp = await client.post(
                        f"{base_url.rstrip('/')}/internal/ops-alerts",
                        json={"code": "model_unavailable", "detail": detail},
                        headers=headers,
                    )
                    sent_ok = 200 <= resp.status_code < 300
                    if not sent_ok:
                        logger.warning(
                            "[credential_health] model_unavailable ops alert HTTP %s (provider=%s, model=%s)",
                            resp.status_code,
                            prov,
                            model,
                        )
            except Exception as exc:
                logger.warning(
                    "[credential_health] failed sending model_unavailable ops alert (provider=%s, model=%s): %s",
                    prov,
                    model,
                    type(exc).__name__,
                )
                sent_ok = False

            if sent_ok and claimed_lease and redis_client is not None:
                try:
                    await redis_client.set(
                        cooldown_key,
                        str(int(time.time())),
                        ex=cooldown_ttl,
                    )
                except Exception as exc:
                    logger.warning(
                        "[credential_health] failed extending ops alert cooldown key %s: %s",
                        cooldown_key,
                        type(exc).__name__,
                    )
        finally:
            if not sent_ok and claimed_lease and redis_client is not None:
                try:
                    await redis_client.delete(cooldown_key)
                except Exception as exc:
                    logger.debug(
                        "[credential_health] failed releasing ops alert lease key %s: %s",
                        cooldown_key,
                        type(exc).__name__,
                    )

        return sent_ok
    except Exception as exc:
        logger.warning(
            "[credential_health] unexpected error in send_model_unavailable_alert: %s",
            type(exc).__name__,
        )
        return False


_CREDENTIAL_HEALTH_RECORDED_ATTR = "_dalton_credential_health_recorded"
_BACKGROUND_HEALTH_TASKS: set[asyncio.Task[Any]] = set()


def _mark_exc_health_recorded(exc: BaseException) -> None:
    try:
        setattr(exc, _CREDENTIAL_HEALTH_RECORDED_ATTR, True)
    except Exception:
        pass


def _extract_subscription_client_context(
    client: Any,
    *,
    model_name: str = "",
    exc: BaseException | None = None,
) -> dict[str, str] | None:
    """Extract subscription metadata from a chat client, or ``None`` for non-OAuth clients."""
    if client is None:
        return None
    from src.dalton.llm.oauth_refresh import oauth_rebuild_spec

    spec = oauth_rebuild_spec(client)
    meta = getattr(client, "metadata", None)
    call_meta = getattr(client, "_call_metadata", None)

    def _meta_str(key: str) -> str:
        for container in (call_meta, meta):
            if isinstance(container, Mapping):
                val = container.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        return ""

    billing = _meta_str("billing_type").lower()
    if spec is None and billing != "oauth":
        return None

    user_id = (spec.user_id if spec is not None else "") or ""
    if not user_id:
        try:
            from langgraph.config import get_config

            cfg_user = (get_config().get("configurable") or {}).get("user_id")
            if cfg_user:
                user_id = str(cfg_user).strip()
        except Exception:
            pass

    provider = (spec.provider if spec is not None else "") or _meta_str("pricing_provider")
    eff_model = (
        (spec.model_name if spec is not None else "")
        or _meta_str("manifest_model")
        or _meta_str("catalog_model")
        or str(model_name or "").strip()
        or str(getattr(client, "model", "") or getattr(client, "model_name", "") or "").strip()
    )
    if not provider and eff_model:
        try:
            from src.dalton.llm.unattended_fallback import _resolve_model_subscription_info

            sub_id, _, _, _ = _resolve_model_subscription_info(eff_model, ignore_custom_models=True)
            if sub_id:
                provider = sub_id
        except Exception:
            pass
    if not provider and exc is not None:
        try:
            from src.dalton.llm.providers.antigravity.client import is_antigravity_capacity_error

            if is_antigravity_capacity_error(exc):
                provider = ANTIGRAVITY_PROVIDER
        except Exception:
            pass

    token_digest_val = (spec.token_digest if spec is not None else "").strip().lower()
    cred_id = ""
    if spec is not None:
        cred_id = (spec.credential_id or "").strip()
        if not cred_id:
            acct = (spec.account_id or "").strip()
            if acct and not acct.startswith("muse-api-key"):
                cred_id = acct

    return {
        "user_id": user_id.strip(),
        "provider": provider.strip(),
        "model_name": eff_model.strip(),
        "token_digest": token_digest_val,
        "credential_id": cred_id,
    }


async def arecord_model_failure_health(
    exc: BaseException,
    *,
    client: Any,
    model_name: str = "",
    capacity_retries_exhausted: bool = False,
) -> None:
    """Record account-ban 403 / exhausted Antigravity capacity 503 and send ops alert.

    Called from ``ModelResilienceMiddleware`` when giving up on a candidate. Never raises
    non-cancellation exceptions and never alters retry, fallback, or error behavior.
    """
    try:
        if getattr(exc, _CREDENTIAL_HEALTH_RECORDED_ATTR, False):
            return

        ban_code = classify_account_ban_403(exc)
        cap_503 = bool(capacity_retries_exhausted and is_capacity_exhausted_503(exc))
        if ban_code is None and not cap_503:
            return

        if cap_503:
            from src.llms.error_classification import (
                has_streamed_output,
                model_call_has_emitted_output,
            )

            if has_streamed_output(exc) or model_call_has_emitted_output():
                cap_503 = False
                if ban_code is None:
                    return

        ctx = _extract_subscription_client_context(
            client,
            model_name=model_name,
            exc=exc,
        )
        if ctx is None or not ctx["user_id"] or not ctx["provider"] or not ctx["model_name"]:
            return

        if ban_code is not None:
            marked = await record_account_ban(
                user_id=ctx["user_id"],
                provider=ctx["provider"],
                error_code=ban_code,
                token_digest=ctx["token_digest"],
                model_name=ctx["model_name"],
            )
            _mark_exc_health_recorded(exc)
            if marked:
                await send_model_unavailable_alert(
                    kind="account_ban",
                    user_id=ctx["user_id"],
                    provider=ctx["provider"],
                    model_name=ctx["model_name"],
                    reason_code=ban_code,
                    credential_id=ctx["credential_id"],
                )
            else:
                logger.warning(
                    "[credential_health] 403 %s did not update credential row; skipping ops alert (provider=%s, model=%s)",
                    ban_code,
                    ctx["provider"],
                    ctx["model_name"],
                )
            return

        if cap_503 and ctx["provider"] == ANTIGRAVITY_PROVIDER:
            await record_capacity_unavailable(
                user_id=ctx["user_id"],
                provider=ctx["provider"],
                model_name=ctx["model_name"],
                credential_id=ctx["credential_id"],
            )
            _mark_exc_health_recorded(exc)
            await send_model_unavailable_alert(
                kind="capacity_unavailable",
                user_id=ctx["user_id"],
                provider=ctx["provider"],
                model_name=ctx["model_name"],
                reason_code="capacity_exhausted_503",
                credential_id=ctx["credential_id"],
            )
    except Exception as err:
        logger.warning(
            "[credential_health] arecord_model_failure_health skipped (%s)",
            type(err).__name__,
        )


def schedule_background_health_task(coro: Any) -> asyncio.Task[Any] | None:
    """Schedule a credential-health coroutine on the running loop with strong-ref cleanup."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        try:
            coro.close()
        except Exception:
            pass
        logger.debug(
            "[credential_health] no running event loop; skipping background health task"
        )
        return None
    try:
        task = loop.create_task(coro)
    except Exception:
        # A closing loop must not replace the caller's original error.
        coro.close()
        logger.debug("[credential_health] could not schedule background health task", exc_info=True)
        return None
    _BACKGROUND_HEALTH_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_HEALTH_TASKS.discard)
    return task


def schedule_model_failure_health(
    exc: BaseException,
    *,
    client: Any,
    model_name: str = "",
    capacity_retries_exhausted: bool = False,
) -> asyncio.Task[Any] | None:
    """Schedule ``arecord_model_failure_health`` on the running loop off the critical path.

    - Used by both async and sync ``ModelResilienceMiddleware`` give-up points so slow
      alerts, DB/Redis I/O, or task cancellation never delay or alter the raised 403/503.
    - Holds a strong reference in ``_BACKGROUND_HEALTH_TASKS`` until the task finishes.
    - Never calls ``asyncio.run``, never blocks, and never raises non-cancellation errors.
    """
    try:
        if getattr(exc, _CREDENTIAL_HEALTH_RECORDED_ATTR, False):
            return None
        ban_code = classify_account_ban_403(exc)
        cap_503 = bool(capacity_retries_exhausted and is_capacity_exhausted_503(exc))
        if ban_code is None and not cap_503:
            return None
        if cap_503:
            from src.llms.error_classification import (
                has_streamed_output,
                model_call_has_emitted_output,
            )

            if has_streamed_output(exc) or model_call_has_emitted_output():
                cap_503 = False
                if ban_code is None:
                    return None
        return schedule_background_health_task(
            arecord_model_failure_health(
                exc,
                client=client,
                model_name=model_name,
                capacity_retries_exhausted=cap_503,
            )
        )
    except Exception as err:
        logger.warning(
            "[credential_health] schedule_model_failure_health skipped (%s)",
            type(err).__name__,
        )
        return None


record_model_failure_health_sync = schedule_model_failure_health
