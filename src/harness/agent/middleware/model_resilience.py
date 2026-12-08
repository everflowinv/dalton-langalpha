"""Model resilience middleware: retry with backoff, model fallback, SSE signals.

Replaces the stock langchain ``ModelRetryMiddleware`` + ``ModelFallbackMiddleware``
pair so that:

- non-retryable errors (bad request / auth / unknown model, or a crash in
  parsing the response) skip straight to the next fallback model instead of
  burning retries on a call that cannot succeed,
- a context overflow moves on only to a fallback with a larger window, and
  otherwise goes up to compaction, the one thing that makes the request
  smaller, when the stack has compaction,
- every retry and fallback switch is emitted as a custom stream event
  (``model_retry`` / ``model_fallback``) for the client to render, and
- on total exhaustion the PRIMARY model's exception is re-raised with the full
  attempt trace attached, so the user sees the error for the model they
  configured rather than the last fallback's.
"""

from __future__ import annotations

import asyncio
import math
import random
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, NoReturn
from zoneinfo import ZoneInfo

import structlog
from langchain.agents.middleware.types import (
    AgentMiddleware,
    ExtendedModelResponse,
    ModelCallResult,
    ModelRequest,
    ModelResponse,
)
from langchain_core.messages import AIMessage, AnyMessage
from langgraph.types import Command

<<<<<<< HEAD:src/ptc_agent/agent/middleware/model_resilience.py
from ptc_agent.agent.middleware._utils import append_to_system_message, run_ids  # DALTON-HOOK(model-fallback-identity)
from ptc_agent.agent.middleware.thinking_binding import (
=======
from harness.agent.middleware.utils import run_ids
from harness.agent.middleware.thinking_binding import (
>>>>>>> upstream/main:src/harness/agent/middleware/model_resilience.py
    UNSENT_THINKING_KEY,
    UnsentThinkingState,
    unsent_thinking,
    without_thinking,
)

from src.llms.error_classification import (
    DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS,  # DALTON-HOOK(quota-exhaustion)
    UnfinishedReplyError,
    extract_status_code,
    has_streamed_output,  # DALTON-HOOK(antigravity-capacity-retry)
    is_context_overflow,
    is_mid_stream_error,
    is_retryable_error,
    is_stalled_stream,
    model_call_has_emitted_output,  # DALTON-HOOK(antigravity-capacity-retry)
    quota_exhaustion_seconds,  # DALTON-HOOK(quota-exhaustion)
    refuses_input,
    sdk_status_code,  # DALTON-HOOK(quota-exhaustion)
    track_model_call_output,  # DALTON-HOOK(antigravity-capacity-retry)
)
from src.llms.provider_errors import is_terminal_refusal
from src.llms.input_transformations import (
    BY_DESIGN_DROPS,
    INPUT_TRANSFORMATIONS,
    REPEATED,
    thinking_drops,
)
from src.llms.model_identity import CATALOG_MODEL_KEY, api_model_id, catalog_model, client_label  # DALTON-HOOK(model-fallback-identity)
from src.llms.provider_compaction import is_compaction_request
from src.llms.reasoning_payload import (
    is_unfinished_reply,
    strip_all_reasoning,
    strip_reasoning_references,
)
from src.observability.langsmith_run import stamp_run

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = structlog.get_logger(__name__)

# Attribute attached to the primary exception on total exhaustion. Read by the
# server's ``_build_error_event`` to enrich the SSE error payload with the
# primary model name and the per-model attempt trace.
RESILIENCE_TRACE_ATTR = "__model_resilience__"

_ERROR_SUMMARY_MAX_CHARS = 300

# DALTON-HOOK(antigravity-capacity-retry): Antigravity 503 capacity backoff bounds
# layered onto initial_delay / backoff_factor / max_delay (~5s, 15s, 30s; <= 60s total).
_ANTIGRAVITY_CAPACITY_MIN_INITIAL_DELAY = 5.0
_ANTIGRAVITY_CAPACITY_MIN_BACKOFF_FACTOR = 3.0
_ANTIGRAVITY_CAPACITY_MAX_STEP_DELAY = 30.0
_ANTIGRAVITY_CAPACITY_MAX_TOTAL_WAIT_S = 60.0


def _is_antigravity_capacity_error(exc: BaseException) -> bool:  # DALTON-HOOK(antigravity-capacity-retry)
    try:
        from src.dalton.llm.providers.antigravity.client import (
            is_antigravity_capacity_error,
        )

        return is_antigravity_capacity_error(exc)
    except Exception:
        return False


def _is_cancellation_or_turn_timeout(exc: BaseException) -> bool:  # DALTON-HOOK(antigravity-capacity-retry)
    try:
        from langgraph.errors import GraphBubbleUp, NodeCancelledError, NodeTimeoutError

        if isinstance(exc, (GraphBubbleUp, NodeCancelledError, NodeTimeoutError)):
            return True
    except Exception:
        pass
    return type(exc).__name__ == "TurnTimeLimitError"

_QUOTA_EXHAUSTED_REDIS_PREFIX = "dalton:quota_exhausted"
_HKT = ZoneInfo("Asia/Hong_Kong")

# DALTON-HOOK(antigravity-series): severity rank and atomic non-shortening / non-downgrading
# upsert for shared cooldown records so concurrent late responses never shorten or downgrade
# an active cooldown (e.g. overwriting `plan_limit` with `rate_limited`).
_COOLDOWN_REASON_RANK: dict[str, int] = {
    "out_of_credit": 3,
    "plan_excludes": 3,
    "quota_exceeded": 3,
    "plan_limit": 2,
    "rate_limited": 1,
}

_UPSERT_QUOTA_COOLDOWN_LUA = """
local raw = redis.call('get', KEYS[1])
if not raw then
    redis.call('set', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]))
    return 1
end
local ok, cur = pcall(cjson.decode, raw)
if not ok or type(cur) ~= 'table' then
    redis.call('set', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]))
    return 1
end
local now = tonumber(ARGV[3])
local cur_exp = tonumber(cur['expires_at'])
if not cur_exp or cur_exp <= now then
    redis.call('set', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]))
    return 1
end
local function epoch_to_iso(ts)
    -- DALTON-HOOK(antigravity-series): format UTC ISO-8601 timestamp in Redis Lua without os.date
    local sec = math.floor(ts)
    local us = math.floor((ts - sec) * 1000000 + 0.5)
    if us >= 1000000 then
        sec = sec + 1
        us = us - 1000000
    end
    local tod = sec % 86400
    local z = math.floor((sec - tod) / 86400) + 719468
    local era = math.floor((z >= 0 and z or z - 146096) / 146097)
    local doe = z - era * 146097
    local yoe = math.floor((doe - math.floor(doe / 1460) + math.floor(doe / 36524) - math.floor(doe / 146096)) / 365)
    local y = yoe + era * 400
    local doy = doe - (365 * yoe + math.floor(yoe / 4) - math.floor(yoe / 100))
    local mp = math.floor((5 * doy + 2) / 153)
    local d = doy - math.floor((153 * mp + 2) / 5) + 1
    local m = mp + (mp < 10 and 3 or -9)
    if m <= 2 then y = y + 1 end
    local hh = math.floor(tod / 3600)
    local mm = math.floor((tod % 3600) / 60)
    local ss = tod % 60
    if us > 0 then
        return string.format('%04d-%02d-%02dT%02d:%02d:%02d.%06d+00:00', y, m, d, hh, mm, ss, us)
    end
    return string.format('%04d-%02d-%02dT%02d:%02d:%02d+00:00', y, m, d, hh, mm, ss)
end
local function has_provider_reset(tbl)
    -- DALTON-HOOK(quota-exhaustion): distinguish genuine provider reset timestamps from
    -- explicit null / legacy expires_at-only records so Lua never fabricates refusal.until.
    local pr = tbl['provider_reset_at']
    if pr == cjson.null then
        return false
    end
    if type(pr) == 'string' and pr ~= '' then
        return true
    end
    if type(pr) == 'number' then
        return true
    end
    local ref = tbl['refusal']
    if type(ref) == 'table' and type(ref['until']) == 'string' and ref['until'] ~= '' then
        return true
    end
    return false
end
local function sync_refusal_until(tbl, eff_exp)
    -- DALTON-HOOK(antigravity-series): keep refusal.until aligned when cooldown expires_at is extended,
    -- only when the record carries a provider-reported reset timestamp.
    if not has_provider_reset(tbl) then
        return
    end
    local ref = tbl['refusal']
    if type(ref) == 'table' and ((type(ref['until']) == 'string' and ref['until'] ~= '') or ref['reason'] == 'plan_limit') then
        ref['until'] = epoch_to_iso(eff_exp)
    end
end
local function reason_rank(tbl)
    -- DALTON-HOOK(antigravity-series): rank refusal severity inside atomic Lua upsert
    local ref = tbl['refusal']
    local r = nil
    if type(ref) == 'table' and type(ref['reason']) == 'string' and ref['reason'] ~= '' then
        r = ref['reason']
    elseif tbl['status_code'] == 402 then
        r = 'out_of_credit'
    else
        r = 'plan_limit'
    end
    if r == 'out_of_credit' or r == 'plan_excludes' or r == 'quota_exceeded' then return 3 end
    if r == 'plan_limit' then return 2 end
    if r == 'rate_limited' then return 1 end
    return 0
end
local cur_rank = reason_rank(cur)
local inc_rank = tonumber(ARGV[4])
local inc_exp = tonumber(ARGV[5])
if inc_rank < cur_rank then
    if inc_exp <= cur_exp then
        return 0
    end
    cur['expires_at'] = inc_exp
    sync_refusal_until(cur, inc_exp)
    local ttl = math.max(1, math.ceil(inc_exp - now))
    redis.call('set', KEYS[1], cjson.encode(cur), 'EX', ttl)
    return 1
end
if inc_rank == cur_rank and inc_exp <= cur_exp then
    return 0
end
local inc = cjson.decode(ARGV[1])
local eff_exp = math.max(cur_exp, inc_exp)
inc['expires_at'] = eff_exp
if eff_exp > inc_exp then
    sync_refusal_until(inc, eff_exp)
end
local ttl = math.max(1, math.ceil(eff_exp - now))
redis.call('set', KEYS[1], cjson.encode(inc), 'EX', ttl)
return 1
"""


def _cooldown_reason_rank(reason: str | None) -> int:  # DALTON-HOOK(antigravity-series)
    return _COOLDOWN_REASON_RANK.get(reason or "", 0)


def _extract_cooldown_record_reason(data: Any) -> str | None:  # DALTON-HOOK(antigravity-series)
    if not isinstance(data, dict):
        return None
    ref = data.get("refusal")
    if isinstance(ref, dict):
        raw_reason = ref.get("reason")
        if isinstance(raw_reason, str) and raw_reason:
            return raw_reason
    if data.get("status_code") == 402:
        return "out_of_credit"
    return "plan_limit"


def _extract_exc_refusal_reason(exc: BaseException) -> str | None:  # DALTON-HOOK(antigravity-series)
    attached = getattr(exc, "provider_refusal", None)
    if attached is not None and isinstance(getattr(attached, "reason", None), str):
        return attached.reason
    from src.llms.provider_errors import read_refusal

    ref = read_refusal(exc)
    return ref.reason if ref is not None else None


def _parse_stored_provider_reset_at(  # DALTON-HOOK(quota-exhaustion)
    raw: Any,
) -> datetime | None:
    """Parse a stored ``provider_reset_at`` or ``refusal.until`` value into a UTC datetime."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=timezone.utc) if raw.tzinfo is None else raw.astimezone(timezone.utc)
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val <= 0:
            return None
        try:
            return datetime.fromtimestamp(val, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None
        iso = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            return None
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return None


def _extract_payload_provider_reset_at(  # DALTON-HOOK(quota-exhaustion)
    data: Any,
) -> datetime | None:
    """Extract only a genuine provider-reported reset timestamp from a Redis cooldown payload.

    Returns ``None`` for legacy ``expires_at``-only records and for records whose
    ``provider_reset_at`` is explicitly ``None``.
    """
    if not isinstance(data, dict):
        return None
    if "provider_reset_at" in data:
        return _parse_stored_provider_reset_at(data.get("provider_reset_at"))
    raw_refusal = data.get("refusal")
    if isinstance(raw_refusal, dict) and "until" in raw_refusal:
        return _parse_stored_provider_reset_at(raw_refusal.get("until"))
    return None


def _extract_exc_provider_reset_state(  # DALTON-HOOK(quota-exhaustion)
    exc: BaseException, *, now_epoch: float | None = None
) -> tuple[datetime | None, bool]:
    """Return ``(provider_reset_at, is_synthetic)`` for ``exc``.

    ``is_synthetic`` is ``True`` whenever ``exc`` carries no provider-reported recovery
    timestamp so internal cooldown deadlines are never surfaced as a provider ETA.
    """
    if bool(getattr(exc, "_dalton_reset_at_synthetic", False)):
        return None, True
    cached_reset = _parse_stored_provider_reset_at(
        getattr(exc, "_dalton_provider_reset_at", None)
    )
    if cached_reset is not None:
        return cached_reset, False
    now = time.time() if now_epoch is None else now_epoch
    from src.llms.provider_errors import read_refusal

    extracted = ModelResilienceMiddleware._extract_provider_reset_at(
        exc, read_refusal(exc), now_epoch=now
    )
    if extracted is not None:
        return extracted, False
    return None, True


def _sync_refusal_dict_until(  # DALTON-HOOK(antigravity-series)
    payload: dict[str, Any], expires_at: float
) -> None:
    """Keep embedded ``refusal.until`` aligned when a cooldown record's ``expires_at`` is extended.

    Never fabricates ``refusal.until`` when the record has no provider-reported reset time.
    """
    # DALTON-HOOK(quota-exhaustion): do not populate refusal.until from internal deadlines
    if _extract_payload_provider_reset_at(payload) is None:
        return
    ref = payload.get("refusal")
    if not isinstance(ref, dict):
        return
    if ref.get("until") is not None or ref.get("reason") == "plan_limit":
        updated_ref = dict(ref)
        updated_ref["until"] = datetime.fromtimestamp(expires_at, tz=timezone.utc).isoformat()
        payload["refusal"] = updated_ref


def _with_synced_refusal_until(  # DALTON-HOOK(antigravity-series)
    refusal: Any, expires_at: float
) -> Any:
    """Return ``refusal`` with ``until`` advanced to ``expires_at`` when cooldown is extended."""
    from src.llms.provider_errors import ProviderRefusal

    if not isinstance(refusal, ProviderRefusal):
        return refusal
    # DALTON-HOOK(quota-exhaustion): never fabricate until when refusal has no existing reset time
    if refusal.until is None:
        return refusal
    if refusal.until.timestamp() >= expires_at:
        return refusal
    return ProviderRefusal(
        refusal.reason,
        tier=refusal.tier,
        window=refusal.window,
        until=datetime.fromtimestamp(expires_at, tz=timezone.utc),
    )


def _merge_quota_redis_payload(  # DALTON-HOOK(antigravity-series)
    existing: Any,
    incoming_payload: dict[str, Any],
    incoming_ttl_s: int,
    now: float,
) -> tuple[int, dict[str, Any]] | None:
    """Merge an incoming cooldown record against an existing Redis record without shortening or downgrading.

    Returns ``None`` when ``existing`` is still active and strictly supersedes ``incoming_payload``.
    """
    if not isinstance(existing, dict):
        return incoming_ttl_s, incoming_payload
    raw_cur_exp = existing.get("expires_at")
    if not isinstance(raw_cur_exp, (int, float)) or not math.isfinite(float(raw_cur_exp)):
        return incoming_ttl_s, incoming_payload
    cur_exp = float(raw_cur_exp)
    if cur_exp <= now:
        return incoming_ttl_s, incoming_payload

    # DALTON-HOOK(antigravity-series): preserve higher severity and later expiry with synced refusal.until
    cur_rank = _cooldown_reason_rank(_extract_cooldown_record_reason(existing))
    inc_rank = _cooldown_reason_rank(_extract_cooldown_record_reason(incoming_payload))
    raw_inc_exp = incoming_payload.get("expires_at")
    inc_exp = (
        float(raw_inc_exp)
        if isinstance(raw_inc_exp, (int, float)) and math.isfinite(float(raw_inc_exp))
        else now + incoming_ttl_s
    )

    if inc_rank < cur_rank:
        if inc_exp <= cur_exp:
            return None
        merged = dict(existing)
        merged["expires_at"] = inc_exp
        _sync_refusal_dict_until(merged, inc_exp)
        return max(1, math.ceil(inc_exp - now)), merged

    if inc_rank == cur_rank and inc_exp <= cur_exp:
        return None

    eff_exp = max(cur_exp, inc_exp)
    merged = dict(incoming_payload)
    merged["expires_at"] = eff_exp
    if eff_exp > inc_exp:
        _sync_refusal_dict_until(merged, eff_exp)
    return max(1, math.ceil(eff_exp - now)), merged


def quota_redis_key(  # DALTON-HOOK(quota-exhaustion)
    name: str,
    client: Any,
    *,
    user_id: str | None = None,
) -> str | None:
    """Coordination key scoped by credential owner, provider, vendor/model, and subscription account."""
    if client is None:
        return None
    from src.dalton.credentials import credential_user_id
    from src.dalton.llm.antigravity_series import quota_cooldown_target  # DALTON-HOOK(antigravity-series)
    from src.dalton.llm.oauth_refresh import oauth_rebuild_spec

    spec = oauth_rebuild_spec(client)
    raw_user: str | None = None
    provider: str | None = None
    model_id = name
    cred_id = ""
    is_custom = False
    if spec is not None:
        raw_user = spec.user_id or None
        provider = spec.provider or _stamped(client, "pricing_provider")
        model_id = spec.model_name or name
        is_custom = spec.custom_entry is not None
        cred_id = (spec.credential_id or "").strip()
        if not cred_id:
            acct = (spec.account_id or "").strip()
            if acct and not acct.startswith("muse-api-key"):
                cred_id = acct
    else:
        provider = _stamped(client, "pricing_provider")
        model_id = _stamped(client, "manifest_model") or catalog_model(client) or name
        raw_user = user_id
        if not raw_user:
            try:
                from langgraph.config import get_config

                cfg_user = (get_config().get("configurable") or {}).get("user_id")
                raw_user = str(cfg_user) if cfg_user else None
            except Exception:
                raw_user = None
        if not raw_user and _stamped(client, "billing_type") == "platform":
            raw_user = "platform"

    if not raw_user or not provider or not model_id:
        return None
    if raw_user != "platform":
        try:
            cred_user = credential_user_id(str(raw_user))
        except Exception:
            cred_user = str(raw_user)
    else:
        cred_user = "platform"
    if not cred_user:
        return None
    # DALTON-HOOK(antigravity-series): built-in antigravity-oauth models share a
    # disjoint `:vendor:{vendor}` namespace; other providers and custom models
    # use `:model:{model_id}`.
    scope_kind, target = quota_cooldown_target(provider, model_id, is_custom=is_custom)
    base = f"{_QUOTA_EXHAUSTED_REDIS_PREFIX}:{cred_user}:{provider}:{scope_kind}:{target}"
    return f"{base}:{cred_id}" if cred_id else base


def format_quota_cooldown_message(  # DALTON-HOOK(quota-exhaustion)
    model_name: str,
    expires_at: float | int | None,
) -> str:
    """Format an actionable pre-dispatch quota exhaustion message with HKT recovery time."""
    ts = (
        float(expires_at)
        if isinstance(expires_at, (int, float))
        else time.time() + DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS
    )
    dt_hkt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(_HKT)
    when = dt_hkt.strftime("%Y-%m-%d %H:%M") + " HKT"
    label = model_name or "当前模型"
    return (
        f"{label} 的订阅额度已用完，预计 {when} 恢复；"
        "可以换用其他模型派发，或等恢复后再派"
    )


def _format_cooldown_refusal_message(  # DALTON-HOOK(antigravity-series)
    model_name: str,
    expires_at: float | int | None,
    *,
    reason: str | None = None,
    shared_antigravity_vendor: bool = False,
) -> str:
    """Format a pre-dispatch cooldown refusal message according to the stored refusal reason."""
    label = model_name or "当前模型"
    if shared_antigravity_vendor:
        tail_wait = "同一 Antigravity 账户下，该厂商的模型共用冷却；请选择其他厂商的可用模型，或等恢复后再试"
        tail_later = "同一 Antigravity 账户下，该厂商的模型共用冷却；请选择其他厂商的可用模型，或稍后再试"
        tail_topup = "同一 Antigravity 账户下，该厂商的模型共用冷却；请选择其他厂商的可用模型，或充值后再试"
    else:
        tail_wait = "可以换用其他模型派发，或等恢复后再派"
        tail_later = "可以换用其他模型派发，或稍后再派"
        tail_topup = "可以换用其他模型派发，或充值后再派"
    if reason == "rate_limited":
        if isinstance(expires_at, (int, float)):
            dt_hkt = datetime.fromtimestamp(float(expires_at), tz=timezone.utc).astimezone(_HKT)
            when = dt_hkt.strftime("%Y-%m-%d %H:%M") + " HKT"
            return f"{label} 当前触发请求频率限制，预计 {when} 恢复；{tail_later}"
        return f"{label} 当前触发请求频率限制；{tail_later}"
    if reason == "out_of_credit":
        return f"{label} 的账户余额已用完；{tail_topup}"
    if reason == "quota_exceeded":
        if isinstance(expires_at, (int, float)):
            dt_hkt = datetime.fromtimestamp(float(expires_at), tz=timezone.utc).astimezone(_HKT)
            when = dt_hkt.strftime("%Y-%m-%d %H:%M") + " HKT"
            return f"{label} 的配额已用完，预计 {when} 恢复；{tail_wait}"
        return f"{label} 的配额已用完；{tail_wait}"
    if reason == "plan_limit" and not isinstance(expires_at, (int, float)):
        return f"{label} 的订阅额度已用完；{tail_wait}"
    if shared_antigravity_vendor:
        ts = (
            float(expires_at)
            if isinstance(expires_at, (int, float))
            else time.time() + DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS
        )
        dt_hkt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(_HKT)
        when = dt_hkt.strftime("%Y-%m-%d %H:%M") + " HKT"
        return f"{label} 的订阅额度已用完，预计 {when} 恢复；{tail_wait}"
    return format_quota_cooldown_message(label, expires_at)


async def check_oauth_quota_cooldown_info(  # DALTON-HOOK(subagent-quota-fallback)
    client: Any,
    *,
    model_name: str = "",
    user_id: str | None = None,
) -> tuple[str | None, str | None]:
    """Return ``(refusal_message, reason)`` when an OAuth client is in Redis cooldown."""
    if client is None:
        return None, None
    from src.dalton.llm.oauth_refresh import oauth_rebuild_spec

    spec = oauth_rebuild_spec(client)
    billing = _stamped(client, "billing_type")
    if billing != "oauth" and spec is None:
        return None, None
    label = (
        model_name
        or (spec.model_name if spec is not None else "")
        or _stamped(client, "manifest_model")
        or catalog_model(client)
        or client_label(client)
        or ""
    )
    redis_key = quota_redis_key(label, client, user_id=user_id)
    if redis_key is None:
        return None, None
    try:
        from src.utils.cache.redis_cache import get_cache_client

        data = await get_cache_client().get(redis_key)
    except Exception as err:
        logger.debug(
            "[ModelResilience] Redis pre-dispatch quota read unavailable, failing open",
            key=redis_key,
            error=str(err),
        )
        return None, None
    if not isinstance(data, dict):
        return None, None
    expires_at = data.get("expires_at")
    if isinstance(expires_at, (int, float)) and float(expires_at) <= time.time():
        return None, None
    # DALTON-HOOK(antigravity-series): honor the stored refusal classification verbatim
    # (never turn a recorded `rate_limited` cooldown into "订阅额度已用完").
    refusal_raw = data.get("refusal")
    reason: str | None = _extract_cooldown_record_reason(data)
    reset_at: float | int | None = expires_at
    if isinstance(refusal_raw, dict):
        raw_reason = refusal_raw.get("reason")
        if isinstance(raw_reason, str) and raw_reason:
            reason = raw_reason
        if reason == "plan_limit":
            raw_until = refusal_raw.get("until")
            if isinstance(raw_until, str) and raw_until:
                try:
                    reset_at = datetime.fromisoformat(raw_until).timestamp()
                except ValueError:
                    reset_at = None
            else:
                reset_at = None
    display = label or str(data.get("model") or "当前模型")
    shared_vendor = ":antigravity-oauth:vendor:" in redis_key
    msg = _format_cooldown_refusal_message(
        display,
        reset_at,
        reason=reason,
        shared_antigravity_vendor=shared_vendor,
    )
    return msg, reason


async def check_oauth_quota_cooldown(  # DALTON-HOOK(quota-exhaustion)
    client: Any,
    *,
    model_name: str = "",
    user_id: str | None = None,
) -> str | None:
    """Return a pre-dispatch refusal message when an OAuth client is in Redis cooldown."""
    msg, _reason = await check_oauth_quota_cooldown_info(
        client,
        model_name=model_name,
        user_id=user_id,
    )
    return msg


class _RemoteQuotaExhaustedError(RuntimeError):  # DALTON-HOOK(quota-exhaustion)
    """Refusal placeholder reconstructed from Redis or shared cooldown state."""

    # DALTON-HOOK(antigravity-series): preserve expires_at and structured ProviderRefusal
    # so stream_errors renders a subscription plan_limit card with reset time (and keeps
    # provider plan tier/window such as Codex's).
    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        *,
        expires_at: float | None = None,
        provider_refusal: Any = None,
        provider_reset_at: datetime | None = None,
        reset_at_synthetic: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.expires_at = expires_at
        self.provider_refusal = provider_refusal
        # DALTON-HOOK(quota-exhaustion): carry provider-reset provenance across wrappers
        self._dalton_provider_reset_at = provider_reset_at
        self._dalton_reset_at_synthetic = bool(reset_at_synthetic)

#: The ``response_metadata`` key naming the fallback that wrote an answer. Its
#: usage counts that model's tokens, so compaction measures nothing for the
#: primary by it.
FALLBACK_KEY = "model_fallback"

_as_sent: ContextVar[bool] = ContextVar("model_resilience_as_sent", default=False)
_fallback: ContextVar[bool] = ContextVar("model_resilience_fallback", default=False)


def answering_as_fallback() -> bool:
    """Whether the model call in progress is a fallback answering for the
    primary, whose state the thread goes back to: what the primary's
    reasoning is bound to stays as it was (``SystemPinMiddleware``)."""
    return _fallback.get()


@contextmanager
def _answering(index: int) -> Iterator[None]:
    token = _fallback.set(index > 0)
    try:
        yield
    finally:
        _fallback.reset(token)

_STRIP_ERROR_MAX_CHARS = 1000


@contextmanager
def as_sent() -> Iterator[None]:
    """Model calls made inside go to the primary as sent, retried but never
    moved to a fallback or stripped of reasoning: for an answer only that
    model reading that request can give, such as a summary of what only its
    provider can read."""
    token = _as_sent.set(True)
    try:
        yield
    finally:
        _as_sent.reset(token)


def _last_message_id(request: ModelRequest) -> str | None:
    """The newest message of the state the call was made from."""
    state = getattr(request, "state", None)
    messages = state.get("messages") if isinstance(state, dict) else None
    return getattr(messages[-1], "id", None) if messages else None


def _stripped_ids(sent: list[AnyMessage], stripped: list[AnyMessage]) -> list[str]:
    """The ids of the messages in ``sent`` the strip changed or removed."""
    kept = {id(message) for message in stripped}
    return [m.id for m in sent if id(m) not in kept and getattr(m, "id", None)]


def _keep_unsent(request: ModelRequest) -> ModelRequest:
    """``request`` with the messages sent without their reasoning sent so
    again, where no compaction view already did it."""
    messages = without_thinking(request.messages, unsent_thinking(getattr(request, "state", None)))
    return request if messages is request.messages else request.override(messages=messages)


def _report_drops(response: ModelResponse, model: str, sent: list[AnyMessage]) -> None:
    """Log and stamp the earlier thinking the API dropped before answering.

    One line per answer with any, so a thread's count is a sum over its own
    log lines and runs, whichever worker served each call. A block dropped
    again because the request still sends it counts as ``repeated``, judged
    against the newest answer in ``sent`` that carries the list, so the sum
    counts each loss once.
    """
    earlier = next(
        (
            m
            for m in reversed(sent)
            if isinstance(m, AIMessage)
            and INPUT_TRANSFORMATIONS in (getattr(m, "response_metadata", None) or {})
        ),
        None,
    )
    for message in getattr(response, "result", None) or ():
        counts = thinking_drops(message, earlier)
        if not counts:
            continue
        log = logger.info if set(counts) <= BY_DESIGN_DROPS | {REPEATED} else logger.warning
        thread_id, agent = run_ids()
        log(
            "[ModelResilience] earlier thinking dropped by the provider",
            model=model,
            thread_id=thread_id,
            agent=agent,
            **counts,
        )
        stamp_run(thinking_dropped=counts)


def _refuse_unfinished(response: Any) -> None:
    """Raise for an answer whose stream ended before its response did, so the
    loop retries it rather than the thread keeping it (``is_unfinished_reply``)."""
    result = getattr(getattr(response, "model_response", response), "result", None)
    if any(is_unfinished_reply(message) for message in result or ()):
        raise UnfinishedReplyError("the stream ended before the response completed")


def _summarize_error(exc: BaseException) -> str:
    text = str(exc) or type(exc).__name__
    # DALTON-HOOK(fallback-reason-log): scrub credentials before logging or
    # checkpointing fallback error text.
    try:
        from src.server.utils.error_sanitization import sanitize_error_text

        text = sanitize_error_text(text)
    except Exception:
        pass
    return text[:_ERROR_SUMMARY_MAX_CHARS]


@dataclass(slots=True)
class _Recovery:
    """One more attempt on the same candidate: back off, or send a fixed request.

    ``request`` set means the payload was repaired rather than merely retried,
    which the caller records so it only escalates once per candidate.
    """

    delay: float = 0.0
    request: ModelRequest | None = None


def _stamped(model: Any, key: str) -> str | None:
    """A fact ``LLM.get_llm()`` stamped in a client's metadata: the namespace
    fallback names are in, or who pays (``billing_type``). None for an
    unstamped client."""
    metadata = getattr(model, "metadata", None)
    value = metadata.get(key) if isinstance(metadata, dict) else None
    return value if isinstance(value, str) and value else None


def _window(model: Any) -> int | None:
    """The context window a client's profile declares, None when it declares none."""
    profile = getattr(model, "profile", None)
    window = profile.get("max_input_tokens") if isinstance(profile, dict) else None
    return window if isinstance(window, int) and window > 0 else None


def _mark(response: ModelResponse, marks: dict[str, str]) -> None:
    for msg in getattr(response, "result", None) or ():
        if isinstance(msg, AIMessage):
            msg.response_metadata = {**(msg.response_metadata or {}), **marks}


def _distinct(fallbacks: list[tuple[str, Any]], primary: str | None) -> list[tuple[str, Any]]:
    """``fallbacks`` without ``primary`` and without a name listed twice.

    Moving to the model that just failed re-sends the same request to it, so
    the "fallback" is one more identical attempt that fails the same way.
    """
    seen = {primary} if primary else set()
    distinct = []
    for name, client in fallbacks:
        if name not in seen:
            seen.add(name)
            distinct.append((name, client))
    return distinct


def build_fallback_pairs(config: Any) -> list[tuple[str, Any]]:
    """Resolve ``(display_name, client)`` pairs for the configured fallbacks.

    Prefers the pre-resolved OAuth/BYOK-aware clients (with the parallel names
    list kept aligned by ``_resolve_fallback_clients``); falls back to
    resolving names via the platform manifest. A name with no usable key is
    skipped, as the chat path does: a fallback that cannot run must not stop
    the graph from building for the primary.
    """
    clients = getattr(config, "fallback_llm_clients", None)
    if clients is not None:
        names = getattr(config, "fallback_llm_names", None)
        if names and len(names) == len(clients):
            return list(zip(names, clients))
        return [(api_model_id(client) or type(client).__name__, client) for client in clients]

    fallback_names = getattr(config.llm, "fallback", None) or []
    if not fallback_names:
        return []
    from src.llms import get_llm_by_type

    pairs = []
    for name in fallback_names:
        try:
            pairs.append((name, get_llm_by_type(name)))
        except Exception as e:
            logger.warning(
                "[ModelResilience] Skipping unusable fallback model",
                model=name,
                error=str(e),
            )
    return pairs


@dataclass
class _AttemptRecord:
    model: str
    exc: Exception
    status_code: int | None
    attempts: int


def _stable_lane(namespace: str) -> str:  # DALTON-HOOK(quota-exhaustion)
    """The stable lane of a checkpoint namespace: everything after the last
    ``NS_SEP`` — the per-execution segment — dropped.

    LangGraph composes a nested node's namespace as
    ``<parent>{NS_SEP}<node>{NS_END}<task id>`` (``NS_SEP`` is ``|`` and
    ``NS_END`` is ``:`` — ``langgraph/pregel/_algo.py`` ``checkpoint_ns =
    f"{parent_ns}{NS_SEP}{name}"`` / ``task_checkpoint_ns =
    f"{checkpoint_ns}{NS_END}{task_id}"``), and the task id is minted per
    execution: the main agent's model calls read ``model:<uuid>`` on one
    call and a fresh uuid the next. LangGraph's own subgraph plumbing
    derives the stable parent the same way — ``split(NS_SEP)[:-1]``
    (``langgraph/pregel/_tools.py``, ``pregel/_messages.py``). The main
    graph collapses to the root (``""``); a subagent keeps its
    ``task:<id>`` prefix.
    """
    from langgraph.constants import NS_SEP

    return NS_SEP.join(namespace.split(NS_SEP)[:-1])


class ModelResilienceMiddleware(AgentMiddleware):
    """Retry + fallback across models with client-visible progress events.

    One instance is shared across the main and subagent stacks, so all loop
    state is call-local.
    """

    state_schema = UnsentThinkingState

    def __init__(
        self,
        *,
        primary_name: str,
        primary_client: Any | None = None,
        fallbacks: list[tuple[str, Any]] | None = None,
        max_retries: int = 3,
        backoff_factor: float = 2.0,
        initial_delay: float = 1.0,
        max_delay: float = 60.0,
        jitter: bool = True,
        compacts_overflow: bool = False,
        user_id: str | None = None,
        # DALTON-HOOK(quota-exhaustion): optional per-turn channel chat $0 subscription fallback controller
        channel_quota_fallback: Any = None,
    ) -> None:
        super().__init__()
        self.primary_name = primary_name
        self.primary_client = primary_client
        self.user_id = user_id
        self._channel_quota_fallback = channel_quota_fallback  # DALTON-HOOK(quota-exhaustion)
        # Repeats only; the model a request targets is dropped per request,
        # as the instance is shared into subagents on other models.
        self.fallbacks = _distinct(list(fallbacks or []), None)
        self.max_retries = max_retries
        self.backoff_factor = backoff_factor
        self.initial_delay = initial_delay
        self.max_delay = max_delay
        self.jitter = jitter
        # Whether a compaction middleware outside this one takes an overflow.
        # Without one, nothing would make the request smaller, so an overflow
        # moves down the chain like any other refusal, where a fallback with a
        # longer window may take it.
        self.compacts_overflow = compacts_overflow
        # DALTON-HOOK(oauth-dispatch): clients rebuilt after a mid-turn 401, keyed by the
        # id of the client they replace (kept alongside, so the id cannot be reused). Lives
        # on this per-build instance only; every later call of the turn uses the fresh one.
        self._oauth_replacements: dict[int, tuple[Any, Any]] = {}
        # DALTON-HOOK(quota-exhaustion): candidates this run has judged out of
        # quota — a 402 balance refusal or a quota 429 whose reset outlasts
        # every backoff below — as ``name -> (refills_at_monotonic, refusal)``.
        # Instance state, like the OAuth replacements above: the instance is
        # built per turn and shared with its subagents, so the memory lasts
        # exactly one run and crosses no process boundary. A named horizon
        # re-admits the candidate once it has elapsed, so a short Retry-After
        # never benches a model for a whole turn.
        self._quota_exhausted: dict[str, tuple[float, Exception]] = {}
        # DALTON-HOOK(quota-exhaustion): (lane, benched, switched-to) pairs a
        # bench-driven switch has already announced this run.
        self._quota_notified: set[tuple[str, str, str]] = set()

    def _current_client(self, client: Any) -> Any:  # DALTON-HOOK(oauth-dispatch)
        hit = self._oauth_replacements.get(id(client))
        return hit[1] if hit is not None and hit[0] is client else client

    async def _refresh_oauth_client(self, base: Any, failed: Any) -> Any | None:  # DALTON-HOOK(oauth-dispatch)
        from src.dalton.llm.oauth_refresh import rebuild_oauth_client

        fresh = await rebuild_oauth_client(failed)
        if fresh is not None:
            self._oauth_replacements[id(base)] = (base, fresh)
        return fresh

    # ------------------------------------------------------------------
    # Helpers

    def _catalog_name(self, request: ModelRequest) -> str | None:
        """The catalog name of the model ``request`` targets, None for an
        unstamped client. The instance is shared into subagent stacks, so the
        configured name is claimed only for a request on the primary client;
        a subagent's own client names itself."""
        if self.primary_client is None or request.model is self.primary_client:
            return self.primary_name
        return catalog_model(request.model)

    def _primary_display_name(self, request: ModelRequest) -> str:
        return (
            self._catalog_name(request)
            or api_model_id(request.model)
            or type(request.model).__name__
        )

    def _with_fallback_identity(  # DALTON-HOOK(model-fallback-identity)
        self,
        req: ModelRequest,
        original_request: ModelRequest,
        fallback_name: str,
        fallback_client: Any,
    ) -> ModelRequest:
        """Attach a request-only note on fallback calls so the model knows its
        own identity and which designated model it stands in for (named
        directly, since not every graph renders a ``<model>`` block). A
        fallback that binds its reasoning to the prefix (Claude, GPT-6.2 on;
        see ``binds_reasoning``) stays untouched, so ``SystemPinMiddleware``
        keeps the pinned system message byte for byte and never stores the
        note in the pin."""
        from ptc_agent.agent.middleware.thinking_binding import binds_reasoning

        if not hasattr(req, "system_message") or binds_reasoning(fallback_client):
            return req
        primary_label = (
            client_label(original_request.model, self._catalog_name(original_request))
            or self._primary_display_name(original_request)
        )
        fallback_label = (
            client_label(fallback_client, fallback_name)
            or fallback_name
            or api_model_id(fallback_client)
            or type(fallback_client).__name__
        )
        note = (
            f"[Fallback call] This individual call was moved to fallback model "
            f"{fallback_label}; the model the server designated for this run is {primary_label}."
        )
        try:
            return req.override(
                system_message=append_to_system_message(req.system_message, note)
            )
        except TypeError:
            return req

    def _calculate_delay(
        self, retry_number: int, *, capacity_backoff: bool = False  # DALTON-HOOK(antigravity-capacity-retry)
    ) -> float:
        # Local copy of langchain.agents.middleware._retry.calculate_delay
        # (private module — not imported to survive library refactors).
        initial = self.initial_delay
        factor = self.backoff_factor
        cap = self.max_delay
        if capacity_backoff:  # DALTON-HOOK(antigravity-capacity-retry)
            initial = max(initial, _ANTIGRAVITY_CAPACITY_MIN_INITIAL_DELAY) if initial > 0 else 0.0
            factor = max(factor, _ANTIGRAVITY_CAPACITY_MIN_BACKOFF_FACTOR) if factor > 0 else 0.0
            cap = min(cap, _ANTIGRAVITY_CAPACITY_MAX_STEP_DELAY)
        if factor == 0.0:
            delay = initial
        else:
            delay = initial * (factor**retry_number)
        delay = min(delay, cap)
        if self.jitter and delay > 0:
            jitter_amount = delay * 0.25
            delay += random.uniform(-jitter_amount, jitter_amount)
            delay = max(0, delay)
            if capacity_backoff:  # DALTON-HOOK(antigravity-capacity-retry)
                delay = min(delay, cap)
        return delay

    @staticmethod
    def _turn_deadline_remaining_s() -> float | None:  # DALTON-HOOK(antigravity-capacity-retry)
        """Seconds left until the run's wall-clock deadline, or None when untimed."""
        try:
            from langgraph.config import get_config
            from ptc_agent.agent.middleware.runtime_context.turn import TURN_DEADLINE_KEY

            configurable = get_config().get("configurable") or {}
        except Exception:
            return None
        deadline = configurable.get(TURN_DEADLINE_KEY)
        if isinstance(deadline, (int, float)) and not isinstance(deadline, bool):
            return float(deadline) - time.time()
        return None

    def _fits_capacity_retry_budget(  # DALTON-HOOK(antigravity-capacity-retry)
        self, delay: float, waited_s: float
    ) -> bool:
        """Whether another Antigravity 503 backoff fits inside the 60s wait cap and turn deadline."""
        remaining_wait_s = _ANTIGRAVITY_CAPACITY_MAX_TOTAL_WAIT_S - waited_s
        if remaining_wait_s <= 0 or delay > remaining_wait_s:
            return False
        remaining_s = self._turn_deadline_remaining_s()
        if remaining_s is not None and (remaining_s <= 0 or delay >= remaining_s):
            return False
        return True

    @staticmethod
    def _emit(payload: dict[str, Any]) -> None:
        try:
            from langgraph.config import get_stream_writer

            writer = get_stream_writer()
            if writer is not None:
                writer(payload)
        except Exception:
            # Stream writer is unavailable outside a streaming graph run
            # (tests, sync invocations); resilience must not depend on it.
            logger.debug("[ModelResilience] stream_writer unavailable, skipping event")

    def _emit_retry(
        self,
        model: str,
        attempt: int,
        exc: Exception,
        status_code: int | None,
        delay: float,
    ) -> None:
        # ``attempt`` counts calls that have failed so far; the retry about to
        # happen is attempt + 1 of max_retries + 1 total.
        error_summary = _summarize_error(exc)
        # DALTON-HOOK(antigravity-capacity-retry): log retry attempts so backoff waits are visible in server logs.
        logger.warning(
            "[ModelResilience] Retrying model call",
            model=model,
            attempt=attempt,
            max_retries=self.max_retries,
            status_code=status_code,
            delay_seconds=round(delay, 2),
            error=error_summary,
        )
        self._emit(
            {
                "type": "model_retry",
                "model": model,
                "attempt": attempt,
                "max_retries": self.max_retries,
                "error": error_summary,
                "status_code": status_code,
                "delay_seconds": round(delay, 2),
            }
        )

    def _emit_fallback(
        self,
        record: _AttemptRecord,
        to_model: str,
        to_client: Any,
        request: ModelRequest,
        *,
        from_is_primary: bool,
    ) -> None:
        # Unlike retries, fallbacks must survive replay: push_ui_message
        # dual-writes the record to the custom stream (live SSE) and the
        # checkpointed ``ui`` channel, which replay projects per turn. The
        # turn's records keep no step, so the record names the message the
        # call followed, which replay places the notice after.
        error_type = type(record.exc).__name__
        error_summary = _summarize_error(record.exc)
        props = {
            "from_model": record.model,
            "to_model": to_model,
            "from_is_primary": from_is_primary,
            "error": error_summary,
            "error_type": error_type,
            "status_code": record.status_code,
            "attempts_on_from": record.attempts,
        }
        # A switch can change who pays, so the notice says who pays for the
        # model it moved to.
        if (paid_by := _stamped(to_client, "billing_type")) is not None:
            props["to_paid_by"] = paid_by
            # The provider the call went through. A model the user added on a
            # sign-in may share its name with another provider's model, so the
            # name alone does not say which plan pays.
            if (provider := _stamped(to_client, "pricing_provider")) is not None:
                props["to_provider"] = provider
        # DALTON-HOOK(fallback-reason-log): emit a server WARNING log with
        # from_model, to_model, status_code, error_type, and sanitized error
        # snippet so mid-turn model switches are traceable in logs and durable
        # model_fallback run/ui records.
        logger.warning(
            "[ModelResilience] Switching model on fallback",
            from_model=record.model,
            to_model=to_model,
            from_is_primary=from_is_primary,
            status_code=record.status_code,
            error_type=error_type,
            attempts_on_from=record.attempts,
            error=error_summary,
        )
        try:
            from langgraph.graph.ui import push_ui_message

            after = _last_message_id(request)
            push_ui_message(
                name="model_fallback",
                props=props,
                metadata={"after_message_id": after} if after else None,
            )
        except Exception:
            # Runtime context is unavailable outside a graph run (tests, sync
            # invocations); resilience must not depend on it.
            logger.debug("[ModelResilience] ui emit unavailable, skipping fallback event")

    def _raise_exhausted(
        self, records: list[_AttemptRecord], raised: Exception | None = None
    ) -> NoReturn:
        """Raise ``raised``, else the primary's error, with the attempt trace."""
        primary = records[0]
        exc = raised or primary.exc
        trace = {
            "model": primary.model,
            "attempted_models": [
                {
                    "model": r.model,
                    "error": _summarize_error(r.exc),
                    "status_code": r.status_code,
                    "attempts": r.attempts,
                }
                for r in records
            ],
        }
        try:
            setattr(exc, RESILIENCE_TRACE_ATTR, trace)
        except Exception:
            # Exceptions with __slots__ reject arbitrary attributes; the
            # primary error still surfaces, just without the trace.
            pass
        logger.warning(
            "[ModelResilience] Context overflow, left to compaction"
            if raised is not None and self._hands_up(raised)
            else "[ModelResilience] All models exhausted",
            primary_model=primary.model,
            attempted=[r.model for r in records],
        )
        raise exc

    def _hands_up(self, exc: Exception) -> bool:
        return self.compacts_overflow and is_context_overflow(exc)

    def _build_benched_refusal(  # DALTON-HOOK(antigravity-series)
        self, primary_name: str, remembered: tuple[float, Exception]
    ) -> tuple[Exception, int | None]:
        """Build the refusal raised when ``primary_name`` was skipped on cooldown.

        Reuses the frozen ``ProviderRefusal`` captured when the refusal was first
        recorded (so relative resets never drift and plain 429 rate limits stay
        ``rate_limited`` rather than becoming ``plan_limit``).
        """
        from src.llms.provider_errors import ProviderRefusal

        refills_at_mono, orig_exc = remembered
        status = extract_status_code(orig_exc)
        # DALTON-HOOK(quota-exhaustion): keep provider-reset provenance across skip wrappers
        provider_reset_at, reset_at_synthetic = _extract_exc_provider_reset_state(orig_exc)

        if isinstance(orig_exc, _RemoteQuotaExhaustedError):
            eff_status = status if isinstance(status, int) else 429
            frozen_refusal = orig_exc.provider_refusal
            if isinstance(frozen_refusal, ProviderRefusal):
                if frozen_refusal.reason == "plan_limit":
                    until_dt = frozen_refusal.until
                    expires_at = until_dt.timestamp() if until_dt is not None else None
                    msg = (
                        format_quota_cooldown_message(primary_name, expires_at)
                        if expires_at is not None
                        else f"{primary_name} 的订阅额度已用完，请换用其他模型或稍后重试"
                    )
                    return (
                        _RemoteQuotaExhaustedError(
                            msg,
                            eff_status,
                            expires_at=expires_at,
                            provider_refusal=frozen_refusal,
                            provider_reset_at=provider_reset_at,
                            reset_at_synthetic=reset_at_synthetic,
                        ),
                        eff_status,
                    )
                return (
                    _RemoteQuotaExhaustedError(
                        str(orig_exc),
                        eff_status,
                        expires_at=orig_exc.expires_at,
                        provider_refusal=frozen_refusal,
                        provider_reset_at=provider_reset_at,
                        reset_at_synthetic=reset_at_synthetic,
                    ),
                    eff_status,
                )
            return orig_exc, eff_status

        remaining_s = (
            max(0.0, refills_at_mono - time.monotonic())
            if math.isfinite(refills_at_mono)
            else math.inf
        )
        frozen_refusal, expires_at = self._freeze_cooldown_refusal(orig_exc, remaining_s)
        if isinstance(frozen_refusal, ProviderRefusal) and frozen_refusal.reason == "plan_limit":
            eff_status = status if isinstance(status, int) else 429
            until_dt = frozen_refusal.until
            exp_ts = until_dt.timestamp() if until_dt is not None else None
            msg = (
                format_quota_cooldown_message(primary_name, exp_ts)
                if exp_ts is not None
                else f"{primary_name} 的订阅额度已用完，请换用其他模型或稍后重试"
            )
            return (
                _RemoteQuotaExhaustedError(
                    msg,
                    eff_status,
                    expires_at=exp_ts,
                    provider_refusal=frozen_refusal,
                    provider_reset_at=provider_reset_at,
                    reset_at_synthetic=reset_at_synthetic,
                ),
                eff_status,
            )
        if isinstance(frozen_refusal, ProviderRefusal) and frozen_refusal.reason == "rate_limited":
            eff_status = status if isinstance(status, int) else 429
            return (
                _RemoteQuotaExhaustedError(
                    str(orig_exc),
                    eff_status,
                    expires_at=expires_at,
                    provider_refusal=frozen_refusal,
                    provider_reset_at=provider_reset_at,
                    reset_at_synthetic=reset_at_synthetic,
                ),
                eff_status,
            )
        return orig_exc, status

    def _raise_run_exhausted(  # DALTON-HOOK(quota-exhaustion)
        self,
        records: list[_AttemptRecord],
        candidates: list[tuple[str, Any | None]],
        request: ModelRequest,
        *,
        primary_skipped: bool | None = None,
        raised: Exception | None = None,  # DALTON-HOOK(antigravity-capacity-retry)
    ) -> NoReturn:
        """The total-exhaustion raise, quota-aware.

        Every candidate benched leaves no attempt to trace — construct an
        ``attempts=0`` record for the current request's primary so the raised
        exception carries ``RESILIENCE_TRACE_ATTR`` and its HTTP status instead
        of surfacing as an unclassified internal error. And when the primary
        sits this call out on a bench while remaining candidates failed, prepend
        its zero-attempt refusal without duplicating a primary that actually
        ran this call.
        """
        # DALTON-HOOK(antigravity-series): resolve primary cooldown via effective
        # candidate client, attach attempts=0 trace when all skipped, and avoid
        # duplicating primary when it ran and failed on this call.
        if not records and self._quota_exhausted and candidates:
            primary_name, primary_client = candidates[0]
            eff_primary = request.model if primary_client is None else primary_client
            primary_scope = self._quota_scope_key(primary_name, eff_primary)
            remembered = self._quota_exhausted.get(primary_scope)
            if remembered is None:
                remembered = next(iter(self._quota_exhausted.values()))
            refusal, status = self._build_benched_refusal(primary_name, remembered)
            primary = _AttemptRecord(primary_name, refusal, status, 0)
            return self._raise_exhausted([primary])
        # DALTON-HOOK(antigravity-capacity-retry): when a fallback Antigravity model
        # already emitted output (e.g. MAX_TOKENS continuation or mid-stream) and then
        # hit a capacity 503, report that 503 instead of an earlier primary 429.
        if (
            raised is None
            and records
            and _is_antigravity_capacity_error(records[-1].exc)
            and (
                has_streamed_output(records[-1].exc)
                or model_call_has_emitted_output()
            )
        ):
            raised = records[-1].exc
        if records and candidates:
            primary_name, primary_client = candidates[0]
            was_skipped = (
                primary_skipped
                if primary_skipped is not None
                else not any(r.model == primary_name for r in records)
            )
            if was_skipped:
                eff_primary = request.model if primary_client is None else primary_client
                primary_scope = self._quota_scope_key(primary_name, eff_primary)
                benched = self._quota_exhausted.get(primary_scope)
                if benched is not None and self._quota_skipped(primary_name, eff_primary):
                    refusal, status = self._build_benched_refusal(primary_name, benched)
                    primary = _AttemptRecord(primary_name, refusal, status, 0)
                    return self._raise_exhausted([primary, *records], raised)
        return self._raise_exhausted(records, raised)

    def _raise_overflow(self, records: list[_AttemptRecord], exc: Exception) -> NoReturn:
        """Hand an overflow up to compaction, which sits outside this middleware.

        Reached once no fallback with a larger window is left: one no larger
        is sent the same history and refuses it the same way, so the compacted
        request is the one worth sending, and it comes back through here with
        the whole chain. The overflow is what is raised even when another
        candidate failed otherwise, since it is the failure the compaction can
        act on.
        """
        self._raise_exhausted(records, exc)

    @staticmethod
    def _worth_trying(
        request: ModelRequest, candidate: tuple[str, Any | None], refused_at: float | None
    ) -> bool:
        """Whether ``candidate`` may take a request a window of ``refused_at``
        refused as too long; every candidate may before any overflow. A window
        that is not declared is not known to be larger."""
        if refused_at is None:
            return True
        window = _window(request.model if candidate[1] is None else candidate[1])
        return window is not None and window > refused_at

    def _next_tried(
        self,
        request: ModelRequest,
        candidates: list[tuple[str, Any | None]],
        index: int,
        refused_at: float | None,
    ) -> int | None:
        # DALTON-HOOK(quota-exhaustion): a candidate benched as out of quota
        # is named by no switch — announcing a move to a model this call
        # would never dial misleads the user's trace.
        for j in range(index + 1, len(candidates)):
            cand_name, cand_client = candidates[j]
            effective = request.model if cand_client is None else cand_client
            if not self._quota_skipped(cand_name, effective) and self._worth_trying(
                request, candidates[j], refused_at
            ):
                return j
        return None

    @staticmethod
    def _credit_gate_exhausted() -> bool:  # DALTON-HOOK(budget-gate)
        from ptc_agent.agent.middleware.credit_gate import current_credit_gate

        gate = current_credit_gate.get()
        if gate is None:
            return False
        lease = gate.lease
        return bool(lease.should_stop(lease.spend()))

    def _retry_budget_s(self) -> float:  # DALTON-HOOK(quota-exhaustion)
        """The whole backoff this middleware could wait out on one candidate,
        without jitter — the yardstick a quota reset horizon is weighed
        against."""
        return sum(
            min(self.initial_delay * (self.backoff_factor**i), self.max_delay)
            for i in range(self.max_retries)
        )

    def _quota_horizon_s(self, exc: Exception) -> float | None:  # DALTON-HOOK(quota-exhaustion)
        try:
            return quota_exhaustion_seconds(exc)
        except Exception:
            return None

    def _local_quota_skipped(self, scope_key: str) -> bool:  # DALTON-HOOK(antigravity-series)
        """Whether ``scope_key`` is still benched locally in this middleware instance."""
        benched = self._quota_exhausted.get(scope_key)
        return benched is not None and time.monotonic() < benched[0]

    _EXPLICIT_SUBSCRIPTION_QUOTA_PHRASES: tuple[str, ...] = (
        "subscription quota",
        "quota exhausted",
        "usage window resets",
        "your usage window",
    )

    @staticmethod
    def _is_confirmed_subscription_quota(  # DALTON-HOOK(antigravity-series)
        exc: BaseException, orig_refusal: Any
    ) -> bool:
        """True only when ``exc`` explicitly identifies a subscription quota/plan limit.

        Preserves Gemini per-minute rate limits (which include ``exceeded your
        current quota`` alongside per-minute metrics and are classified as
        ``rate_limited`` by ``read_refusal``).
        """
        if orig_refusal is not None and orig_refusal.reason == "plan_limit":
            return True
        try:
            from src.dalton.llm.providers.antigravity.client import (
                antigravity_quota_reset_seconds,
            )

            if antigravity_quota_reset_seconds(exc) is not None:
                return True
        except Exception:
            pass
        from src.llms.error_classification import iter_exception_chain

        for current in iter_exception_chain(exc):
            parts = [str(current)]
            body = getattr(current, "body", None)
            if isinstance(body, dict):
                parts.append(str(body))
            response = getattr(current, "response", None)
            resp_text = getattr(response, "text", None) if response is not None else None
            if isinstance(resp_text, str):
                parts.append(resp_text)
            lowered = " ".join(parts).lower()
            if any(
                phrase in lowered
                for phrase in ModelResilienceMiddleware._EXPLICIT_SUBSCRIPTION_QUOTA_PHRASES
            ):
                return True
        return False

    @staticmethod
    def _freeze_cooldown_refusal(  # DALTON-HOOK(antigravity-series)
        exc: Exception,
        horizon: float,
        *,
        now_epoch: float | None = None,
        orig_refusal: Any = None,
    ) -> tuple[Any, float | None]:
        """Classify ``exc`` once on first receipt and freeze relative reset times into absolute UTC."""
        from src.llms.provider_errors import ProviderRefusal, read_refusal

        now = time.time() if now_epoch is None else now_epoch
        status = extract_status_code(exc)
        if orig_refusal is None:
            orig_refusal = read_refusal(exc)

        horizon_ts = now + horizon if math.isfinite(horizon) and horizon > 0 else None

        if orig_refusal is not None and orig_refusal.reason in (
            "out_of_credit",
            "quota_exceeded",
            "plan_excludes",
        ):
            refusal_ts = orig_refusal.until.timestamp() if orig_refusal.until is not None else None
            if refusal_ts is not None and horizon_ts is not None and horizon_ts > refusal_ts:
                until_dt = datetime.fromtimestamp(horizon_ts, tz=timezone.utc)
                return (
                    ProviderRefusal(
                        orig_refusal.reason,
                        tier=orig_refusal.tier,
                        window=orig_refusal.window,
                        until=until_dt,
                    ),
                    horizon_ts,
                )
            exp_ts = refusal_ts if refusal_ts is not None else horizon_ts
            return orig_refusal, exp_ts

        if ModelResilienceMiddleware._is_confirmed_subscription_quota(exc, orig_refusal):
            # DALTON-HOOK(antigravity-series): pick the later reset when body resets_in_seconds and Retry-After disagree
            refusal_ts = orig_refusal.until.timestamp() if (orig_refusal is not None and orig_refusal.until is not None) else None
            if refusal_ts is not None and horizon_ts is not None:
                if horizon_ts > refusal_ts:
                    exp_ts = horizon_ts
                    until_dt = datetime.fromtimestamp(exp_ts, tz=timezone.utc)
                else:
                    until_dt = orig_refusal.until
                    exp_ts = refusal_ts
            elif refusal_ts is not None:
                until_dt = orig_refusal.until
                exp_ts = refusal_ts
            elif horizon_ts is not None:
                exp_ts = horizon_ts
                until_dt = datetime.fromtimestamp(exp_ts, tz=timezone.utc)
            else:
                exp_ts = None
                until_dt = None
            return (
                ProviderRefusal(
                    "plan_limit",
                    tier=orig_refusal.tier if orig_refusal is not None else None,
                    window=orig_refusal.window if orig_refusal is not None else None,
                    until=until_dt,
                ),
                exp_ts,
            )

        if status == 402:
            return ProviderRefusal("out_of_credit"), None

        if status == 429 or (orig_refusal is not None and orig_refusal.reason == "rate_limited"):
            return ProviderRefusal("rate_limited"), horizon_ts

        return orig_refusal, horizon_ts

    @staticmethod
    def _parse_provider_reset_value(  # DALTON-HOOK(quota-exhaustion)
        raw: Any, now_epoch: float
    ) -> datetime | None:
        """Parse a provider-reported Unix epoch (s/ms) or ISO-8601 reset timestamp in the future."""
        if raw is None or isinstance(raw, bool):
            return None
        epoch: float | None = None
        if isinstance(raw, (int, float)):
            epoch = float(raw)
        elif isinstance(raw, str):
            cleaned = raw.strip()
            if not cleaned:
                return None
            try:
                epoch = float(cleaned)
            except ValueError:
                iso = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
                try:
                    dt = datetime.fromisoformat(iso)
                except ValueError:
                    return None
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                dt_utc = dt.astimezone(timezone.utc)
                return dt_utc if dt_utc.timestamp() > now_epoch else None
        if epoch is None or not math.isfinite(epoch) or epoch <= 0:
            return None
        if epoch > 1e12:
            epoch /= 1000.0
        if epoch <= now_epoch:
            return None
        try:
            return datetime.fromtimestamp(epoch, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            # A finite but out-of-range reset value (e.g. 1e30) is unparseable, not fatal.
            return None

    @staticmethod
    def _extract_provider_reset_at(  # DALTON-HOOK(quota-exhaustion)
        exc: BaseException, orig_refusal: Any, *, now_epoch: float
    ) -> datetime | None:
        """Return the parsed future provider-reported reset timestamp, or None when absent/unparseable."""
        if bool(getattr(exc, "_dalton_reset_at_synthetic", False)):
            return None
        candidates: list[datetime] = []
        orig_until = getattr(orig_refusal, "until", None) if orig_refusal is not None else None
        if isinstance(orig_until, datetime):
            dt_utc = (
                orig_until.replace(tzinfo=timezone.utc)
                if orig_until.tzinfo is None
                else orig_until.astimezone(timezone.utc)
            )
            if dt_utc.timestamp() > now_epoch:
                candidates.append(dt_utc)
        raw_expires_at = getattr(exc, "expires_at", None)
        if (
            isinstance(raw_expires_at, (int, float))
            and not isinstance(raw_expires_at, bool)
            and math.isfinite(float(raw_expires_at))
            and float(raw_expires_at) > now_epoch
        ):
            candidates.append(datetime.fromtimestamp(float(raw_expires_at), tz=timezone.utc))
        try:
            from src.dalton.llm.providers.antigravity.client import (
                antigravity_quota_reset_seconds,
            )

            ag_s = antigravity_quota_reset_seconds(exc)
            if (
                isinstance(ag_s, (int, float))
                and not isinstance(ag_s, bool)
                and math.isfinite(float(ag_s))
                and float(ag_s) > 0
            ):
                candidates.append(datetime.fromtimestamp(now_epoch + float(ag_s), tz=timezone.utc))
        except Exception:
            pass
        from src.llms.error_classification import _extract_resets_at_raw, iter_exception_chain

        for current in iter_exception_chain(exc):
            if bool(getattr(current, "_dalton_reset_at_synthetic", False)):
                continue
            response = getattr(current, "response", None)
            headers = getattr(response, "headers", None)
            if hasattr(headers, "get"):
                ra_raw = headers.get("Retry-After")
                if ra_raw is None:
                    ra_raw = headers.get("retry-after")
                if ra_raw is not None and not isinstance(ra_raw, bool):
                    try:
                        parsed_ra = float(str(ra_raw).strip())
                    except (TypeError, ValueError):
                        parsed_ra = None
                    if parsed_ra is not None and math.isfinite(parsed_ra) and parsed_ra > 0:
                        candidates.append(
                            datetime.fromtimestamp(now_epoch + parsed_ra, tz=timezone.utc)
                        )
                for hdr in (
                    "anthropic-ratelimit-unified-5h-reset",
                    "anthropic-ratelimit-unified-7d-reset",
                    "anthropic-ratelimit-unified-reset",
                ):
                    parsed_hdr = ModelResilienceMiddleware._parse_provider_reset_value(
                        headers.get(hdr), now_epoch
                    )
                    if parsed_hdr is not None:
                        candidates.append(parsed_hdr)
            parsed_reset = ModelResilienceMiddleware._parse_provider_reset_value(
                _extract_resets_at_raw(current), now_epoch
            )
            if parsed_reset is not None:
                candidates.append(parsed_reset)
        return max(candidates) if candidates else None

    def _evaluate_cooldown(  # DALTON-HOOK(antigravity-series)
        self, exc: Exception, *, now_epoch: float | None = None
    ) -> tuple[float | None, Any, float | None]:
        """Evaluate cooldown horizon and freeze classification/reset once on first receipt.

        Reconciles body reset timestamps (e.g. Codex ``resets_in_seconds`` / ``resets_at``)
        and ``Retry-After`` headers by taking the later of the two so the error card,
        local bench, and Redis cooldown record always share one exact absolute ``until``.
        """
        from src.llms import provider_errors as _pe

        # DALTON-HOOK(quota-exhaustion): real HTTP 5xx is always a transient upstream error,
        # never a quota cooldown, even if response headers/body mention quota strings.
        real_status = sdk_status_code(exc)
        if isinstance(real_status, int) and 500 <= real_status < 600:
            return None, None, None

        now = time.time() if now_epoch is None else now_epoch
        pe_now = _pe.datetime.now(timezone.utc)
        orig_refusal = _pe.read_refusal(exc)
        horizon = self._quota_horizon_s(exc)
        if (
            orig_refusal is not None
            and orig_refusal.reason in ("plan_limit", "quota_exceeded")
            and orig_refusal.until is not None
        ):
            delta = (orig_refusal.until - pe_now).total_seconds()
            if math.isfinite(delta) and delta > 0:
                if horizon is None:
                    horizon = delta
                elif math.isfinite(horizon):
                    horizon = max(horizon, delta)
        if horizon is None:
            return None, orig_refusal, None
        frozen_refusal, frozen_expires_at = self._freeze_cooldown_refusal(
            exc, horizon, now_epoch=now, orig_refusal=orig_refusal
        )
        # DALTON-HOOK(quota-exhaustion): record the parsed provider-reported reset timestamp
        # separately from the internal cooldown horizon; when no valid provider reset time
        # could be parsed (e.g. missing/empty/unparseable Retry-After), mark synthetic so
        # channel fallback notices omit recovery time instead of showing a fabricated ETA.
        provider_reset_dt = self._extract_provider_reset_at(
            exc, orig_refusal, now_epoch=now
        )
        if provider_reset_dt is not None:
            try:
                setattr(exc, "_dalton_provider_reset_at", provider_reset_dt)
            except Exception:
                pass
        else:
            try:
                setattr(exc, "_dalton_reset_at_synthetic", True)
            except Exception:
                pass
        return horizon, frozen_refusal, frozen_expires_at

    @staticmethod
    def _serialize_provider_refusal(refusal: Any) -> dict[str, Any] | None:  # DALTON-HOOK(antigravity-series)
        """Serialize a frozen ProviderRefusal (e.g. plan_limit / rate_limited + Codex tier/window/until)."""
        if refusal is None:
            return None
        out: dict[str, Any] = {"reason": refusal.reason}
        if refusal.tier is not None:
            out["tier"] = refusal.tier
        if refusal.window is not None:
            out["window"] = refusal.window
        if refusal.until is not None:
            out["until"] = refusal.until.isoformat()
        return out

    @staticmethod
    def _deserialize_provider_refusal(  # DALTON-HOOK(antigravity-series)
        raw: Any,
        *,
        status_code: int | None,
        expires_at: float | None,
    ) -> Any:
        from src.llms.claude_code import PLAN_LIMITS
        from src.llms.provider_errors import ProviderRefusal

        until_dt = (
            datetime.fromtimestamp(expires_at, tz=timezone.utc)
            if isinstance(expires_at, (int, float))
            else None
        )
        if isinstance(raw, dict):
            reason = raw.get("reason")
            tier = raw.get("tier") if isinstance(raw.get("tier"), str) and raw.get("tier") else None
            raw_window = raw.get("window")
            window = raw_window if raw_window in PLAN_LIMITS else None
            raw_until = raw.get("until")
            parsed_until: datetime | None = None
            if isinstance(raw_until, str) and raw_until:
                try:
                    parsed_until = datetime.fromisoformat(raw_until)
                except ValueError:
                    parsed_until = None
            if reason == "plan_limit":
                return ProviderRefusal(
                    "plan_limit",
                    tier=tier,
                    window=window,
                    until=parsed_until,
                )
            if reason in ("rate_limited", "out_of_credit", "quota_exceeded", "plan_excludes"):
                return ProviderRefusal(reason, tier=tier, window=window, until=parsed_until)
        if status_code == 402:
            return ProviderRefusal("out_of_credit")
        return ProviderRefusal("plan_limit", until=until_dt)

    def _apply_remote_quota_state(  # DALTON-HOOK(antigravity-series)
        self, scope_key: str, name: str, data: Any
    ) -> bool:
        if not isinstance(data, dict):
            return False
        expires_at = data.get("expires_at")
        if isinstance(expires_at, (int, float)):
            exp_ts = float(expires_at)
            remaining = exp_ts - time.time()
        else:
            remaining = float(DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS)
            exp_ts = time.time() + remaining
        if remaining <= 0:
            return False
        raw_status = data.get("status_code")
        status_code = raw_status if isinstance(raw_status, int) else 429
        # DALTON-HOOK(quota-exhaustion): distinguish internal cooldown deadline (`expires_at`)
        # from provider-reported recovery time (`provider_reset_at`) when hydrating from Redis.
        # Legacy unstructured records (no `provider_reset_at` and no dict `refusal`) retain
        # UI plan_limit classification/reset compatibility via `expires_at`, while marking
        # `reset_at_synthetic=True` so channel fallback notices omit any fabricated ETA.
        raw_refusal = data.get("refusal")
        provider_reset_dt = _extract_payload_provider_reset_at(data)
        has_provider_reset = provider_reset_dt is not None
        legacy_unstructured = (
            "provider_reset_at" not in data
            and not isinstance(raw_refusal, dict)
            and isinstance(expires_at, (int, float))
        )
        provider_refusal = self._deserialize_provider_refusal(
            raw_refusal,
            status_code=status_code,
            expires_at=exp_ts if (has_provider_reset or legacy_unstructured) else None,
        )
        msg = str(data.get("message") or format_quota_cooldown_message(name, exp_ts))
        refusal = _RemoteQuotaExhaustedError(
            msg,
            status_code,
            expires_at=exp_ts,
            provider_refusal=provider_refusal,
            provider_reset_at=provider_reset_dt,
            reset_at_synthetic=not has_provider_reset,
        )
        self._remember_quota_exhausted_local(
            scope_key,
            remaining,
            refusal,
            frozen_refusal=provider_refusal,
            frozen_expires_at=exp_ts,
        )
        return True

    @staticmethod
    def _build_quota_redis_payload(  # DALTON-HOOK(quota-exhaustion)
        name: str,
        horizon: float,
        exc: Exception,
        *,
        frozen_refusal: Any = None,
        frozen_expires_at: float | None = None,
        now_epoch: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        from src.llms.provider_errors import read_refusal

        now = time.time() if now_epoch is None else now_epoch
        orig_refusal = read_refusal(exc)
        # DALTON-HOOK(antigravity-series): persist the frozen classification and absolute reset time.
        if frozen_refusal is None:
            frozen_refusal, computed_exp = ModelResilienceMiddleware._freeze_cooldown_refusal(
                exc, horizon, now_epoch=now, orig_refusal=orig_refusal
            )
            if frozen_expires_at is None:
                frozen_expires_at = computed_exp
        if (
            isinstance(frozen_expires_at, (int, float))
            and math.isfinite(float(frozen_expires_at))
            and float(frozen_expires_at) > now
        ):
            exp_ts = float(frozen_expires_at)
            ttl_s = max(1, math.ceil(exp_ts - now))
        elif math.isfinite(horizon) and horizon > 0:
            ttl_s = max(1, math.ceil(horizon))
            exp_ts = now + ttl_s
        else:
            ttl_s = DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS
            exp_ts = now + ttl_s
        # DALTON-HOOK(quota-exhaustion): persist internal cooldown deadline (`expires_at`) and
        # parsed provider-reported recovery timestamp (`provider_reset_at`) separately so channel
        # fallback notices only show a recovery time when the provider actually reported a
        # parseable reset timestamp (write null on missing/unparseable fields while keeping the
        # internal cooldown intact).
        provider_reset_dt: datetime | None = None
        if not bool(getattr(exc, "_dalton_reset_at_synthetic", False)):
            cached_reset = getattr(exc, "_dalton_provider_reset_at", None)
            if isinstance(cached_reset, datetime):
                provider_reset_dt = (
                    cached_reset.replace(tzinfo=timezone.utc)
                    if cached_reset.tzinfo is None
                    else cached_reset.astimezone(timezone.utc)
                )
            else:
                provider_reset_dt = ModelResilienceMiddleware._extract_provider_reset_at(
                    exc, orig_refusal, now_epoch=now
                )
        payload: dict[str, Any] = {
            "expires_at": exp_ts,
            "provider_reset_at": (
                provider_reset_dt.isoformat() if provider_reset_dt is not None else None
            ),
            "message": str(exc)[:_ERROR_SUMMARY_MAX_CHARS],
            "status_code": extract_status_code(exc),
            "model": name,
        }
        refusal_data = ModelResilienceMiddleware._serialize_provider_refusal(frozen_refusal)
        if refusal_data is not None:
            if provider_reset_dt is None:
                refusal_data.pop("until", None)
            else:
                refusal_data["until"] = provider_reset_dt.isoformat()
            payload["refusal"] = refusal_data
        return ttl_s, payload

    @staticmethod
    def _run_sync_cache_call(coro_fn: Callable[[], Awaitable[Any]]) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro_fn())
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(lambda: asyncio.run(coro_fn())).result(timeout=2.0)

    def _sync_redis_get(self, redis_key: str) -> Any:  # DALTON-HOOK(quota-exhaustion)
        import json
        import redis as sync_redis
        import redis.asyncio as async_redis
        from src.utils.cache.redis_cache import get_cache_client

        cache = get_cache_client()
        if isinstance(getattr(cache, "client", None), async_redis.Redis):
            if not getattr(cache, "enabled", True):
                return None
            with sync_redis.Redis.from_url(
                cache.url,
                socket_timeout=getattr(cache, "socket_timeout", 2),
                socket_connect_timeout=getattr(cache, "socket_connect_timeout", 2),
                decode_responses=False,
            ) as client:
                raw = client.get(redis_key)
                return json.loads(raw) if raw is not None else None
        return self._run_sync_cache_call(lambda: cache.get(redis_key))

    def _sync_redis_set(  # DALTON-HOOK(quota-exhaustion)
        self,
        redis_key: str,
        payload: dict[str, Any],
        ttl_s: int,
        *,
        now_epoch: float | None = None,
    ) -> None:
        # DALTON-HOOK(antigravity-series): atomic non-shortening / non-downgrading upsert in Redis
        import json
        import redis as sync_redis
        import redis.asyncio as async_redis
        from src.utils.cache.redis_cache import get_cache_client

        now = time.time() if now_epoch is None else now_epoch
        cache = get_cache_client()
        if isinstance(getattr(cache, "client", None), async_redis.Redis):
            if not getattr(cache, "enabled", True):
                return
            inc_rank = _cooldown_reason_rank(_extract_cooldown_record_reason(payload))
            inc_exp = float(payload.get("expires_at") or (now + ttl_s))
            with sync_redis.Redis.from_url(
                cache.url,
                socket_timeout=getattr(cache, "socket_timeout", 2),
                socket_connect_timeout=getattr(cache, "socket_connect_timeout", 2),
                decode_responses=False,
            ) as client:
                client.eval(
                    _UPSERT_QUOTA_COOLDOWN_LUA,
                    1,
                    redis_key,
                    json.dumps(payload, ensure_ascii=False),
                    str(ttl_s),
                    str(now),
                    str(inc_rank),
                    str(inc_exp),
                )
            return
        existing = self._run_sync_cache_call(lambda: cache.get(redis_key))
        merged = _merge_quota_redis_payload(existing, payload, ttl_s, now)
        if merged is None:
            return
        eff_ttl_s, eff_payload = merged
        self._run_sync_cache_call(lambda: cache.set(redis_key, eff_payload, ttl=eff_ttl_s))

    def _quota_skipped(  # DALTON-HOOK(antigravity-series)
        self, name: str, client: Any = None
    ) -> bool:
        """Whether ``name`` (or its cooldown scope) is benched locally or in Redis."""
        scope_key = self._quota_scope_key(name, client)
        if self._local_quota_skipped(scope_key):
            return True
        redis_key = self._quota_redis_key(name, client)
        if redis_key is None:
            return False
        try:
            data = self._sync_redis_get(redis_key)
        except Exception as err:
            logger.debug(
                "[ModelResilience] Redis sync quota read unavailable, using local state",
                key=redis_key,
                error=str(err),
            )
            return False
        return self._apply_remote_quota_state(scope_key, name, data)

    def _quota_redis_key(  # DALTON-HOOK(quota-exhaustion)
        self, name: str, client: Any = None
    ) -> str | None:
        """Coordination key scoped by credential owner, provider, vendor/model, and subscription account."""
        target = self._current_client(self.primary_client if client is None else client)
        return quota_redis_key(name, target, user_id=self.user_id)

    def _quota_scope_key(  # DALTON-HOOK(antigravity-series)
        self, name: str, client: Any = None
    ) -> str:
        """Unified local/Redis cooldown scope key; falls back to ``local:model:<name>``."""
        redis_key = self._quota_redis_key(name, client)
        return redis_key if redis_key is not None else f"local:model:{name}"

    async def _aquota_skipped(  # DALTON-HOOK(antigravity-series)
        self, name: str, client: Any = None
    ) -> bool:
        """Check both local memory and Redis advisory quota state (fails open to local)."""
        scope_key = self._quota_scope_key(name, client)
        if self._local_quota_skipped(scope_key):
            return True
        redis_key = self._quota_redis_key(name, client)
        if redis_key is None:
            return False
        try:
            from src.utils.cache.redis_cache import get_cache_client

            data = await get_cache_client().get(redis_key)
        except Exception as err:
            logger.debug(
                "[ModelResilience] Redis quota read unavailable, using local state",
                key=redis_key,
                error=str(err),
            )
            return False
        return self._apply_remote_quota_state(scope_key, name, data)

    def _remember_quota_exhausted_local(  # DALTON-HOOK(antigravity-series)
        self,
        scope_key: str,
        horizon: float,
        exc: Exception,
        *,
        frozen_refusal: Any = None,
        frozen_expires_at: float | None = None,
        now_epoch: float | None = None,
    ) -> None:
        """Benches ``scope_key`` without shortening or downgrading an active cooldown."""
        from src.llms.provider_errors import ProviderRefusal

        now_mono = time.monotonic()
        incoming_mono = now_mono + horizon
        # DALTON-HOOK(quota-exhaustion): preserve provider-reset provenance across local bench
        # wrapping and merges so synthetic/internal deadlines never leak as provider ETAs.
        inc_provider_reset, inc_reset_synthetic = _extract_exc_provider_reset_state(
            exc, now_epoch=now_epoch
        )
        cached: Exception = exc
        if frozen_refusal is not None and frozen_refusal.reason in ("plan_limit", "rate_limited"):
            status = extract_status_code(exc)
            eff_status = status if isinstance(status, int) else 429
            eff_refusal = frozen_refusal
            if (
                inc_reset_synthetic
                and not isinstance(exc, _RemoteQuotaExhaustedError)
                and isinstance(frozen_refusal, ProviderRefusal)
                and frozen_refusal.until is not None
            ):
                eff_refusal = ProviderRefusal(
                    frozen_refusal.reason,
                    tier=frozen_refusal.tier,
                    window=frozen_refusal.window,
                    until=None,
                )
            cached = _RemoteQuotaExhaustedError(
                str(exc),
                eff_status,
                expires_at=frozen_expires_at,
                provider_refusal=eff_refusal,
                provider_reset_at=inc_provider_reset,
                reset_at_synthetic=inc_reset_synthetic,
            )
        benched = self._quota_exhausted.get(scope_key)
        if benched is not None and now_mono < benched[0]:
            # DALTON-HOOK(antigravity-series): merge local cooldown without shortening, downgrading, or desyncing refusal.until
            existing_mono, existing_exc = benched
            existing_rank = _cooldown_reason_rank(_extract_exc_refusal_reason(existing_exc))
            incoming_reason = (
                frozen_refusal.reason
                if frozen_refusal is not None
                else _extract_exc_refusal_reason(cached)
            )
            incoming_rank = _cooldown_reason_rank(incoming_reason)
            if incoming_rank < existing_rank:
                if incoming_mono <= existing_mono:
                    return
                updated_existing = existing_exc
                if (
                    isinstance(existing_exc, _RemoteQuotaExhaustedError)
                    and isinstance(frozen_expires_at, (int, float))
                    and (
                        existing_exc.expires_at is None
                        or float(frozen_expires_at) > float(existing_exc.expires_at)
                    )
                ):
                    new_exp = float(frozen_expires_at)
                    existing_provider_reset, existing_reset_synthetic = (
                        _extract_exc_provider_reset_state(existing_exc, now_epoch=now_epoch)
                    )
                    updated_refusal = (
                        existing_exc.provider_refusal
                        if existing_reset_synthetic
                        else _with_synced_refusal_until(
                            existing_exc.provider_refusal, new_exp
                        )
                    )
                    updated_existing = _RemoteQuotaExhaustedError(
                        str(existing_exc),
                        existing_exc.status_code,
                        expires_at=new_exp,
                        provider_refusal=updated_refusal,
                        provider_reset_at=existing_provider_reset,
                        reset_at_synthetic=existing_reset_synthetic,
                    )
                self._quota_exhausted[scope_key] = (incoming_mono, updated_existing)
                return
            if incoming_rank == existing_rank and incoming_mono <= existing_mono:
                return
            # DALTON-HOOK(antigravity-series): keep later expires_at and sync upgraded provider_refusal.until
            eff_mono = max(existing_mono, incoming_mono)
            if (
                isinstance(cached, _RemoteQuotaExhaustedError)
                and isinstance(existing_exc, _RemoteQuotaExhaustedError)
                and isinstance(existing_exc.expires_at, (int, float))
                and (
                    cached.expires_at is None
                    or float(existing_exc.expires_at) > float(cached.expires_at)
                )
            ):
                eff_exp = float(existing_exc.expires_at)
                cached_provider_reset, cached_reset_synthetic = (
                    _extract_exc_provider_reset_state(cached, now_epoch=now_epoch)
                )
                updated_refusal = (
                    cached.provider_refusal
                    if cached_reset_synthetic
                    else _with_synced_refusal_until(cached.provider_refusal, eff_exp)
                )
                cached = _RemoteQuotaExhaustedError(
                    str(cached),
                    cached.status_code,
                    expires_at=eff_exp,
                    provider_refusal=updated_refusal,
                    provider_reset_at=cached_provider_reset,
                    reset_at_synthetic=cached_reset_synthetic,
                )
            self._quota_exhausted[scope_key] = (eff_mono, cached)
            return
        self._quota_exhausted[scope_key] = (incoming_mono, cached)

    def _remember_quota_exhausted(  # DALTON-HOOK(antigravity-series)
        self,
        name: str,
        horizon: float,
        exc: Exception,
        client: Any = None,
        *,
        frozen_refusal: Any = None,
        frozen_expires_at: float | None = None,
        now_epoch: float | None = None,
    ) -> None:
        """Record exhaustion locally and coordinate across workers via Redis (sync)."""
        now = time.time() if now_epoch is None else now_epoch
        if frozen_refusal is None:
            frozen_refusal, frozen_expires_at = self._freeze_cooldown_refusal(
                exc, horizon, now_epoch=now
            )
        scope_key = self._quota_scope_key(name, client)
        self._remember_quota_exhausted_local(
            scope_key,
            horizon,
            exc,
            frozen_refusal=frozen_refusal,
            frozen_expires_at=frozen_expires_at,
            now_epoch=now,
        )
        redis_key = self._quota_redis_key(name, client)
        if redis_key is None:
            return
        ttl_s, payload = self._build_quota_redis_payload(
            name,
            horizon,
            exc,
            frozen_refusal=frozen_refusal,
            frozen_expires_at=frozen_expires_at,
            now_epoch=now,
        )
        try:
            self._sync_redis_set(redis_key, payload, ttl_s, now_epoch=now)
        except Exception as err:
            logger.debug(
                "[ModelResilience] Redis sync quota write unavailable, keeping local state only",
                key=redis_key,
                error=str(err),
            )

    async def _aremember_quota_exhausted(  # DALTON-HOOK(antigravity-series)
        self,
        name: str,
        horizon: float,
        exc: Exception,
        client: Any = None,
        *,
        frozen_refusal: Any = None,
        frozen_expires_at: float | None = None,
        now_epoch: float | None = None,
    ) -> None:
        """Record exhaustion locally and coordinate across workers via Redis."""
        now = time.time() if now_epoch is None else now_epoch
        if frozen_refusal is None:
            frozen_refusal, frozen_expires_at = self._freeze_cooldown_refusal(
                exc, horizon, now_epoch=now
            )
        scope_key = self._quota_scope_key(name, client)
        self._remember_quota_exhausted_local(
            scope_key,
            horizon,
            exc,
            frozen_refusal=frozen_refusal,
            frozen_expires_at=frozen_expires_at,
            now_epoch=now,
        )
        redis_key = self._quota_redis_key(name, client)
        if redis_key is None:
            return
        ttl_s, payload = self._build_quota_redis_payload(
            name,
            horizon,
            exc,
            frozen_refusal=frozen_refusal,
            frozen_expires_at=frozen_expires_at,
            now_epoch=now,
        )
        try:
            # DALTON-HOOK(antigravity-series): non-shortening / non-downgrading Redis cooldown upsert
            import json
            import redis.asyncio as async_redis
            from src.utils.cache.redis_cache import get_cache_client

            cache = get_cache_client()
            raw_client = getattr(cache, "client", None)
            if isinstance(raw_client, async_redis.Redis):
                if not getattr(cache, "enabled", True):
                    return
                inc_rank = _cooldown_reason_rank(_extract_cooldown_record_reason(payload))
                inc_exp = float(payload.get("expires_at") or (now + ttl_s))
                await raw_client.eval(
                    _UPSERT_QUOTA_COOLDOWN_LUA,
                    1,
                    redis_key,
                    json.dumps(payload, ensure_ascii=False),
                    str(ttl_s),
                    str(now),
                    str(inc_rank),
                    str(inc_exp),
                )
            else:
                existing = await cache.get(redis_key)
                merged = _merge_quota_redis_payload(existing, payload, ttl_s, now)
                if merged is not None:
                    eff_ttl_s, eff_payload = merged
                    await cache.set(redis_key, eff_payload, ttl=eff_ttl_s)
        except Exception as err:
            logger.debug(
                "[ModelResilience] Redis quota write unavailable, keeping local state only",
                key=redis_key,
                error=str(err),
            )

    async def _anext_tried(  # DALTON-HOOK(quota-exhaustion)
        self,
        request: ModelRequest,
        candidates: list[tuple[str, Any | None]],
        index: int,
        refused_at: float | None,
    ) -> int | None:
        for j in range(index + 1, len(candidates)):
            cand_name, cand_client = candidates[j]
            effective = request.model if cand_client is None else cand_client
            if not await self._aquota_skipped(cand_name, effective) and self._worth_trying(
                request, candidates[j], refused_at
            ):
                return j
        return None

    def _lane(self) -> str:  # DALTON-HOOK(quota-exhaustion)
        """Which lane this call runs on: the main graph, or the subagent
        namespace a subgraph runs in. A bench notice has to reach the main
        lane even when a subagent armed the bench (subagent frames never
        ride the main stream), so the once-per-run notice guard is keyed
        per lane — on the lane's STABLE key, or every model call would be
        its own lane (see ``_stable_lane``)."""
        try:
            from langgraph.config import get_config

            namespace = (
                get_config().get("configurable") or {}
            ).get("checkpoint_ns") or ""
            return _stable_lane(namespace)
        except Exception:
            return ""


    def _emit_fallback_once(  # DALTON-HOOK(quota-exhaustion)
        self,
        record: _AttemptRecord,
        to_model: str,
        to_client: Any,
        request: ModelRequest,
        *,
        from_is_primary: bool,
    ) -> None:
        """``_emit_fallback`` behind the run's once-per-lane-per-switch
        guard: a failure-driven switch and the later bench-driven skip of
        the same pair announce as one, whichever comes first. The lane key
        is the STABLE one — the raw namespace's per-execution segment would
        make every model call its own lane (codex r2 #3: four calls, four
        notices)."""
        key = (self._lane(), record.model, to_model)
        if key in self._quota_notified:
            return
        self._quota_notified.add(key)
        self._emit_fallback(
            record, to_model, to_client, request, from_is_primary=from_is_primary
        )

    def _notify_bench_switch(  # DALTON-HOOK(antigravity-series)
        self,
        request: ModelRequest,
        candidates: list[tuple[str, Any | None]],
        index: int,
    ) -> None:
        """The fallback notice for a switch the bench itself made: an earlier
        candidate sits this call out on quota, so the call starts on
        ``candidates[index]``. Shaped exactly like a failure-driven switch,
        and emitted at most once per lane and switch pair per run — a
        subagent's notice neither satisfies nor suppresses the main
        agent's."""
        benched_name: str | None = None
        benched_eff_client: Any = None
        for name, cand_client in candidates[:index]:
            eff_client = request.model if cand_client is None else cand_client
            if self._quota_skipped(name, eff_client):
                benched_name = name
                benched_eff_client = eff_client
                break
        if benched_name is None:
            return
        benched_scope = self._quota_scope_key(benched_name, benched_eff_client)
        remembered = self._quota_exhausted.get(benched_scope)
        if remembered is None:
            return
        to_name, to_client = candidates[index]
        self._emit_fallback_once(
            _AttemptRecord(
                benched_name,
                remembered[1],
                extract_status_code(remembered[1]),
                0,
            ),
            to_name,
            to_client,
            request,
            from_is_primary=candidates[0][0] == benched_name,
        )

    def _candidates(self, request: ModelRequest) -> list[tuple[str, Any | None]]:
        primary = (self._primary_display_name(request), None)
        # A compaction request asks the primary's provider for its own
        # summary; another model would answer it as a turn, and the caller
        # has a summarizer of its own to fall back to.
        # DALTON-HOOK(budget-gate): daily/task budget admission precedes fallback
        # selection on both main agent and subagent stacks.
        if (
            is_compaction_request(request.model_settings)
            or _as_sent.get()
            or self._credit_gate_exhausted()
        ):
            return [primary]
        # A subagent on its own model may be one of the fallbacks.
        target = self._catalog_name(request)
        return [primary, *self._on_its_payer(request.model, _distinct(self.fallbacks, target))]

    def _on_its_payer(
        self, model: Any, fallbacks: list[tuple[str, Any]]
    ) -> list[tuple[str, Any]]:
        """A call falls back only onto a model the same party pays for, and a
        call a subscription pays for falls back nowhere.

        The user's own key moves to another of their keys, our credits to
        another model on credits, never across, whoever saved the list: who
        pays for a turn stays what the user chose. The turn's list was built
        for the main model, so a subagent on another payer's model filters it
        too. A subscription (a ChatGPT, Claude or Grok sign-in, or Claude Code)
        answers for itself: its limit or outage ends the call with its own
        card, and the user picks the next model, as Claude Code's plan limit
        always has.
        """
        billing = _stamped(model, "billing_type")
        if billing == "oauth":
            return []
        if billing is None:
            return fallbacks
        return [(name, client) for name, client in fallbacks
                if _stamped(client, "billing_type") == billing]

    def _classify(self, exc: Exception) -> tuple[int | None, bool]:
        status = extract_status_code(exc)
        # DALTON-HOOK(antigravity-capacity-retry): Antigravity 503 capacity/UNAVAILABLE errors
        # retry in place only before any output has been emitted to the user.
        if _is_antigravity_capacity_error(exc):
            return 503, not (
                has_streamed_output(exc) or model_call_has_emitted_output()
            )
        # DALTON-HOOK(quota-exhaustion): real HTTP 5xx is always a transient upstream error
        # and stays retryable on the primary model even if headers/body contain quota hints
        # (including xAI/Grok billing prose like "usage balance exhausted").
        real_status = sdk_status_code(exc)
        if isinstance(real_status, int) and 500 <= real_status < 600:
            return real_status, True
        # A used-up plan or balance arrives as a 429 like any burst limit, but
        # no retry in the next seconds gets past it: move on to the fallback.
        return status, not is_terminal_refusal(exc) and is_retryable_error(exc, status)

    @staticmethod
    def _escalate_reasoning(
        request: ModelRequest, *, references_only: bool = False
    ) -> ModelRequest | None:
        """Rebuild the request without any reasoning payload.

        ``references_only`` answers a server that could not find an item the
        input names: only reasoning sent by id alone can be missing, so that is
        all it strips, and the rest of the history keeps its reasoning. With no
        such item it strips everything, as for a 400.

        ``None`` when there is nothing to strip, so the caller never spends a
        call re-sending an identical request. Retrying in place is safe: a
        request-validation 400 is raised while creating the stream, before any
        chunk is emitted or any token billed.

        Deliberately does *not* also disable thinking. Measured against
        api.anthropic.com and the claude-oauth route across enabled, adaptive and
        interleaved modes: replaying an assistant turn whose thinking block was
        stripped is accepted while thinking is on. Disabling it would buy nothing
        and would mask genuine config 400s — ``max_tokens`` below
        ``thinking.budget_tokens`` succeeds once thinking is off, turning a
        surfaced error into a silently thinking-free answer.
        """
        messages = request.messages
        if references_only:
            messages = strip_reasoning_references(messages)
        if messages is request.messages:
            messages = strip_all_reasoning(messages)
        if messages is request.messages:
            return None
        return request.override(messages=messages)

    def _decide(
        self, exc: Exception, attempts: int, req: ModelRequest, *, escalated: bool
    ) -> tuple[int | None, _Recovery | None]:
        """What to do about a failed attempt, shared by the sync and async loops.

        ``None`` means give up on this candidate. A reasoning-payload 400 is the
        one non-retryable status worth another call: the provider rejected the
        history's reasoning blocks, and the same request without them can
        succeed. So is a 404 naming the request's ``input``, an item there the
        server does not hold, which strips only the reasoning sent by id.
        Detected structurally, the status plus "we did send reasoning", rather
        than by matching provider error prose, which drifts between API versions
        and fails silently when it does. The cost is
        one wasted call when an unrelated refusal coincides with reasoning in
        history, on a turn that is already failing anyway. An answer the strip
        bought is remembered for the thread, so the next call skips the wasted one.

        A mid-stream failure is excluded because that repair cannot apply to it.
        Stripping reasoning answers a request rejected during validation, before
        it ran; a provider that accepted the request, opened the stream and only
        then reported failure has already judged the payload fine, and re-sending
        bills the tokens it emitted a second time. Content rejected by an input
        filter is the case that made this concrete: every attempt is refused
        identically, so the call is pure latency before the fallback that works.

        A stream that went silent past its chunk bound gets one retry, not the
        full count, whether or not its first chunk had arrived: each attempt
        waits out the whole bound before failing, so the full count held one
        candidate for most of an hour before its fallback, and stalls seen in
        prod repeated at the same point on every attempt. A stream the server
        closed before its response finished gets one too: a cut that repeats on
        a fresh connection is the server's limit, and each attempt is billed.

        A context overflow gets nothing, with compaction or without: the same
        request is over the window on every attempt, with or without its
        reasoning, and a provider's summary read as its text instead is no
        smaller for certain. Whether the chain then moves on or hands it to
        compaction is the loop's call.
        """
        status, retryable = self._classify(exc)
        if is_context_overflow(exc):
            return status, None
        if retryable and attempts > 1 and (
            is_stalled_stream(exc) or isinstance(exc, UnfinishedReplyError)
        ):
            retryable = False
        if retryable and attempts <= self.max_retries:
            # DALTON-HOOK(antigravity-capacity-retry): apply capacity backoff schedule for Antigravity 503 UNAVAILABLE.
            return status, _Recovery(
                delay=self._calculate_delay(
                    attempts - 1,
                    capacity_backoff=_is_antigravity_capacity_error(exc),
                )
            )
        missing_item = status == 404 and refuses_input(exc)
        if (
            not escalated
            and (status == 400 or missing_item)
            and not is_mid_stream_error(exc)
            # A 400 that names the account (Anthropic's low credit balance,
            # DashScope's overdue account) refuses the stripped request too.
            and not is_terminal_refusal(exc)
            and not _as_sent.get()
        ):
            stripped = self._escalate_reasoning(req, references_only=missing_item)
            if stripped is not None:
                logger.warning(
                    "[ModelResilience] retrying without reasoning after a refused request",
                    status=status,
                    model=api_model_id(req.model) or type(req.model).__name__,
                    thread_id=run_ids()[0],
                    error=(str(exc) or type(exc).__name__)[:_STRIP_ERROR_MAX_CHARS],
                )
                return status, _Recovery(request=stripped)
        return status, None

    def _answered(
        self,
        response: ModelResponse,
        name: str,
        index: int,
        request: ModelRequest,
        stripped: list[str],
    ) -> ModelCallResult:
        """The answer, stamped with the model that wrote it, and with the
        strip it took kept for the thread's later requests
        (``UnsentThinkingState``). Only the request's own model keeps one: a
        fallback refusing another model's reasoning says nothing about what
        the primary reads."""
        _report_drops(response, name, request.messages)
        marks = {FALLBACK_KEY: name} if index else {}
        catalog = name if index else self._catalog_name(request)
        if catalog:
            marks[CATALOG_MODEL_KEY] = catalog
        _mark(response, marks)
        if index or not stripped:
            return response
        return ExtendedModelResponse(
            model_response=response, command=Command(update={UNSENT_THINKING_KEY: set(stripped)})
        )

    # ------------------------------------------------------------------
    # Hooks

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelCallResult:
        with track_model_call_output():  # DALTON-HOOK(antigravity-capacity-retry)
            return self._wrap_model_call_inner(request, handler)

    def _wrap_model_call_inner(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelCallResult:
        # Sync twin of awrap_model_call. Unused in production (the graph is
        # only driven async) — time.sleep here would stall an event loop.
        request = _keep_unsent(request)
        candidates = self._candidates(request)
        records: list[_AttemptRecord] = []
        # The largest window that refused the request as too long (infinite
        # when it declared none), and the refusal compaction is handed.
        refused_at: float | None = None
        overflow: Exception | None = None
        capacity_wait_s = 0.0  # DALTON-HOOK(antigravity-capacity-retry)

        tried_any = False
        primary_skipped = False
        for index, (name, client) in enumerate(candidates):
            # DALTON-HOOK(quota-exhaustion): a candidate this run already
            # judged out of quota is not re-asked — the refusal that benched
            # it answers identically until the account is topped up. A call
            # that therefore starts on a fallback announces the switch once,
            # exactly as a failure-driven switch does.
            # DALTON-HOOK(antigravity-series): record whether primary was skipped on this call.
            cand_client = request.model if client is None else client
            if self._quota_skipped(name, cand_client):
                if index == 0:
                    primary_skipped = True
                continue
            if not tried_any:
                tried_any = True
                self._notify_bench_switch(request, candidates, index)
            if not self._worth_trying(request, candidates[index], refused_at):
                continue
            req = request if client is None else request.override(model=client)
            if index > 0:  # DALTON-HOOK(model-fallback-identity)
                req = self._with_fallback_identity(req, request, name, req.model)
            attempts = 0
            in_capacity_backoff = False  # DALTON-HOOK(antigravity-capacity-retry)
            escalated = False
            stripped: list[str] = []
            while True:
                attempts += 1
                try:
                    with _answering(index):
                        response = handler(req)
                    _refuse_unfinished(response)
                    return self._answered(response, name, index, request, stripped)
                except Exception as exc:
                    if in_capacity_backoff and _is_cancellation_or_turn_timeout(exc):  # DALTON-HOOK(antigravity-capacity-retry)
                        raise
                    status, recovery = self._decide(
                        exc, attempts, req, escalated=escalated
                    )
                    is_capacity_503 = _is_antigravity_capacity_error(exc)  # DALTON-HOOK(antigravity-capacity-retry)
                    # DALTON-HOOK(quota-exhaustion): a quota refusal whose
                    # reset horizon outlasts every backoff this run could wait
                    # gives up on the candidate now, however retryable a 429
                    # reads on its own, and the run benches it.
                    # DALTON-HOOK(antigravity-series): evaluate & freeze refusal once so
                    # initial error card, local bench, and Redis share one absolute reset.
                    now_epoch = time.time()
                    horizon, frozen_refusal, frozen_expires_at = self._evaluate_cooldown(
                        exc, now_epoch=now_epoch
                    )
                    benched = horizon is not None and horizon > self._retry_budget_s()
                    if benched:
                        recovery = None
                    if recovery is not None and is_capacity_503:  # DALTON-HOOK(antigravity-capacity-retry)
                        if not self._fits_capacity_retry_budget(
                            recovery.delay, capacity_wait_s
                        ):
                            recovery = None
                    if recovery is None:
                        if benched and frozen_refusal is not None:
                            try:
                                setattr(exc, "provider_refusal", frozen_refusal)
                            except Exception:
                                pass
                        records.append(_AttemptRecord(name, exc, status, attempts))
                        if benched:
                            self._remember_quota_exhausted(
                                name,
                                horizon,
                                exc,
                                req.model,
                                frozen_refusal=frozen_refusal,
                                frozen_expires_at=frozen_expires_at,
                                now_epoch=now_epoch,
                            )
                        try:  # DALTON-HOOK(credential-health): record account-ban 403 / exhausted capacity 503 and alert
                            from src.dalton.llm.credential_health import schedule_model_failure_health

                            schedule_model_failure_health(
                                exc,
                                client=req.model,
                                model_name=name,
                                capacity_retries_exhausted=is_capacity_503 and in_capacity_backoff,
                            )
                        except Exception:
                            pass
                        if self._hands_up(exc):
                            overflow = exc
                            refused_at = max(refused_at or 0, _window(req.model) or math.inf)
                        break
                    self._emit_retry(name, attempts, exc, status, recovery.delay)
                    if is_capacity_503:  # DALTON-HOOK(antigravity-capacity-retry)
                        in_capacity_backoff = True
                    if recovery.request is not None:
                        stripped = _stripped_ids(req.messages, recovery.request.messages)
                        req, escalated = recovery.request, True
                    elif recovery.delay > 0:
                        if is_capacity_503:  # DALTON-HOOK(antigravity-capacity-retry)
                            capacity_wait_s += recovery.delay
                        time.sleep(recovery.delay)
                    continue
            # DALTON-HOOK(budget-gate): do not initiate fallback when the budget lease is exhausted
            if self._credit_gate_exhausted():
                break
            # DALTON-HOOK(antigravity-capacity-retry): Antigravity 503 capacity errors never switch models.
            if records and _is_antigravity_capacity_error(records[-1].exc):
                break
            following = self._next_tried(request, candidates, index, refused_at)
            if following is not None:
                to_model, to_client = candidates[following]
                self._emit_fallback_once(
                    records[-1],
                    to_model,
                    to_client,
                    request,
                    from_is_primary=index == 0,
                )

        if overflow is not None:
            self._raise_overflow(records, overflow)
        # DALTON-HOOK(quota-exhaustion): the quota-aware total-exhaustion
        # raise — see ``_raise_run_exhausted``.
        # DALTON-HOOK(antigravity-series): forward request and primary_skipped flag.
        return self._raise_run_exhausted(
            records, candidates, request, primary_skipped=primary_skipped
        )

    async def _acall_single_candidate(  # DALTON-HOOK(quota-exhaustion)
        self,
        *,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
        name: str,
        client: Any,
        index: int,
    ) -> tuple[ModelCallResult | None, _AttemptRecord | None]:
        """Run one fallback candidate through OAuth 401 refresh, transient retry, and cooldown benching."""
        with track_model_call_output(reuse_existing=True):  # DALTON-HOOK(antigravity-capacity-retry)
            return await self._acall_single_candidate_inner(
                request=request,
                handler=handler,
                name=name,
                client=client,
                index=index,
            )

    async def _acall_single_candidate_inner(  # DALTON-HOOK(quota-exhaustion)
        self,
        *,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
        name: str,
        client: Any,
        index: int,
    ) -> tuple[ModelCallResult | None, _AttemptRecord | None]:
        req = request.override(model=client)
        base = req.model
        current = self._current_client(base)
        if current is not base:
            req = req.override(model=current)
        if index > 0:
            req = self._with_fallback_identity(req, request, name, req.model)
        oauth_refreshed = False
        attempts = 0
        capacity_wait_s = 0.0  # DALTON-HOOK(antigravity-capacity-retry)
        in_capacity_backoff = False  # DALTON-HOOK(antigravity-capacity-retry)
        escalated = False
        stripped: list[str] = []
        while True:
            attempts += 1
            try:
                with _answering(index):
                    response = await handler(req)
                _refuse_unfinished(response)
                return self._answered(response, name, index, request, stripped), None
            except Exception as exc:
                if in_capacity_backoff and _is_cancellation_or_turn_timeout(exc):  # DALTON-HOOK(antigravity-capacity-retry)
                    raise
                if not oauth_refreshed and extract_status_code(exc) == 401:
                    oauth_refreshed = True
                    fresh = await self._refresh_oauth_client(base, req.model)
                    if fresh is not None:
                        self._emit_retry(name, attempts, exc, 401, 0.0)
                        req = req.override(model=fresh)
                        attempts = 0
                        continue
                status, recovery = self._decide(
                    exc, attempts, req, escalated=escalated
                )
                is_capacity_503 = _is_antigravity_capacity_error(exc)  # DALTON-HOOK(antigravity-capacity-retry)
                now_epoch = time.time()
                horizon, frozen_refusal, frozen_expires_at = self._evaluate_cooldown(
                    exc, now_epoch=now_epoch
                )
                benched = horizon is not None and horizon > self._retry_budget_s()
                if benched:
                    recovery = None
                if recovery is not None and is_capacity_503:  # DALTON-HOOK(antigravity-capacity-retry)
                    if not self._fits_capacity_retry_budget(
                        recovery.delay, capacity_wait_s
                    ):
                        recovery = None
                if recovery is None:
                    if benched and frozen_refusal is not None:
                        try:
                            setattr(exc, "provider_refusal", frozen_refusal)
                        except Exception:
                            pass
                    if benched:
                        await self._aremember_quota_exhausted(
                            name,
                            horizon,
                            exc,
                            req.model,
                            frozen_refusal=frozen_refusal,
                            frozen_expires_at=frozen_expires_at,
                            now_epoch=now_epoch,
                        )
                    try:  # DALTON-HOOK(credential-health): record account-ban 403 / exhausted capacity 503 and alert
                        from src.dalton.llm.credential_health import schedule_model_failure_health

                        schedule_model_failure_health(
                            exc,
                            client=req.model,
                            model_name=name,
                            capacity_retries_exhausted=is_capacity_503 and in_capacity_backoff,
                        )
                    except Exception:
                        pass
                    return None, _AttemptRecord(name, exc, status, attempts)
                self._emit_retry(name, attempts, exc, status, recovery.delay)
                if is_capacity_503:  # DALTON-HOOK(antigravity-capacity-retry)
                    in_capacity_backoff = True
                if recovery.request is not None:
                    stripped = _stripped_ids(req.messages, recovery.request.messages)
                    req, escalated = recovery.request, True
                elif recovery.delay > 0:
                    if is_capacity_503:  # DALTON-HOOK(antigravity-capacity-retry)
                        capacity_wait_s += recovery.delay
                    await asyncio.sleep(recovery.delay)
                continue

    async def _try_channel_quota_fallback(  # DALTON-HOOK(quota-exhaustion)
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
        *,
        primary_name: str,
        primary_client: Any,
        primary_exc: Exception,
        records: list[_AttemptRecord],
        initial_tried: set[str] | None = None,
    ) -> ModelCallResult | None:
        """Try admitted ``$0`` subscription pool candidates for an eligible channel chat turn."""
        controller = self._channel_quota_fallback
        if controller is None:
            return None
        from src.dalton.llm.unattended_fallback import is_quota_or_auth_switch_trigger

        tried_models: set[str] = set(initial_tried or ())
        tried_models.add(primary_name)
        current_name = primary_name
        current_client = primary_client
        trigger_exc: BaseException = primary_exc
        while True:
            resolved = await controller.resolve_mid_turn_fallback(
                primary_name=current_name,
                primary_client=current_client,
                exc=trigger_exc,
                tried_models=tried_models,
            )
            if resolved is None:
                return None
            cand_name, cand_client, fb_record = resolved
            tried_models.add(cand_name)
            if await self._aquota_skipped(cand_name, cand_client):
                cand_scope = self._quota_scope_key(cand_name, cand_client)
                remembered = self._quota_exhausted.get(cand_scope)
                current_name = cand_name
                current_client = cand_client
                if remembered is not None:
                    benched_exc, _ = self._build_benched_refusal(cand_name, remembered)
                    if is_quota_or_auth_switch_trigger(benched_exc):
                        trigger_exc = benched_exc
                continue
            ans, failed_rec = await self._acall_single_candidate(
                request=request,
                handler=handler,
                name=cand_name,
                client=cand_client,
                index=1,
            )
            if ans is not None:
                controller.record_switch_succeeded(
                    cand_name=cand_name,
                    cand_client=cand_client,
                    record=fb_record,
                )
                self._emit_fallback_once(
                    _AttemptRecord(
                        current_name,
                        trigger_exc if isinstance(trigger_exc, Exception) else primary_exc,
                        extract_status_code(trigger_exc),
                        records[0].attempts if records else 0,
                    ),
                    cand_name,
                    cand_client,
                    request,
                    from_is_primary=current_name == primary_name,
                )
                return ans
            if failed_rec is not None:
                records.append(failed_rec)
                if self._credit_gate_exhausted() or self._hands_up(failed_rec.exc):
                    return None
                if _is_antigravity_capacity_error(failed_rec.exc):  # DALTON-HOOK(antigravity-capacity-retry)
                    return None
                if is_quota_or_auth_switch_trigger(failed_rec.exc):
                    current_name = cand_name
                    current_client = cand_client
                    trigger_exc = failed_rec.exc
                    continue
                return None

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelCallResult:
        with track_model_call_output():  # DALTON-HOOK(antigravity-capacity-retry)
            return await self._awrap_model_call_inner(request, handler)

    async def _awrap_model_call_inner(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelCallResult:
        request = _keep_unsent(request)
        candidates = self._candidates(request)
        records: list[_AttemptRecord] = []
        # The largest window that refused the request as too long (infinite
        # when it declared none), and the refusal compaction is handed.
        refused_at: float | None = None
        overflow: Exception | None = None
        capacity_wait_s = 0.0  # DALTON-HOOK(antigravity-capacity-retry)

        # DALTON-HOOK(quota-exhaustion): on subsequent steps of a channel chat turn that
        # already switched mid-turn, stay on the active $0 subscription fallback candidate.
        _channel_fb_eligible = (
            self._channel_quota_fallback is not None
            and self._lane() == ""
            and not is_compaction_request(request.model_settings)
            and not _as_sent.get()
            and not self._credit_gate_exhausted()
        )
        if _channel_fb_eligible and self._channel_quota_fallback.active_candidate is not None:
            active_name, active_client = self._channel_quota_fallback.active_candidate
            active_exc: Exception | None = None
            if await self._aquota_skipped(active_name, active_client):
                active_scope = self._quota_scope_key(active_name, active_client)
                remembered = self._quota_exhausted.get(active_scope)
                if remembered is not None:
                    active_exc, _ = self._build_benched_refusal(active_name, remembered)
                else:
                    from src.llms.provider_errors import ProviderRefusal

                    active_exc = _RemoteQuotaExhaustedError(
                        f"{active_name} 订阅额度冷却中",
                        429,
                        provider_refusal=ProviderRefusal("plan_limit"),
                        reset_at_synthetic=True,
                    )
            else:
                ans, failed_rec = await self._acall_single_candidate(
                    request=request,
                    handler=handler,
                    name=active_name,
                    client=active_client,
                    index=1,
                )
                if ans is not None:
                    self._channel_quota_fallback.record_model_answered(active_name)
                    return ans
                if failed_rec is not None:
                    records.append(failed_rec)
                    active_exc = failed_rec.exc

            if active_exc is not None:
                if not self._hands_up(active_exc) and not self._credit_gate_exhausted():
                    switched = await self._try_channel_quota_fallback(
                        request,
                        handler,
                        primary_name=active_name,
                        primary_client=active_client,
                        primary_exc=active_exc,
                        records=records,
                        initial_tried={active_name},
                    )
                    if switched is not None:
                        return switched
                if self._hands_up(active_exc):
                    self._raise_overflow(records, active_exc)
                if not records:
                    records.append(
                        _AttemptRecord(
                            active_name,
                            active_exc,
                            extract_status_code(active_exc),
                            0,
                        )
                    )
                return self._raise_run_exhausted(
                    records,
                    candidates,
                    request,
                    raised=(  # DALTON-HOOK(antigravity-capacity-retry)
                        active_exc if _is_antigravity_capacity_error(active_exc) else None
                    ),
                )

        tried_any = False
        primary_skipped = False
        for index, (name, client) in enumerate(candidates):
            # DALTON-HOOK(quota-exhaustion): a candidate this run (or another worker
            # sharing the credential in Redis) already judged out of quota is not
            # re-asked — the refusal that benched it answers identically until the
            # account is topped up. A call that therefore starts on a fallback
            # announces the switch once, exactly as a failure-driven switch does.
            # DALTON-HOOK(antigravity-series): record whether primary was skipped on this call.
            cand_client = request.model if client is None else client
            if await self._aquota_skipped(name, cand_client):
                if index == 0:
                    primary_skipped = True
                continue
            if not tried_any:
                tried_any = True
                self._notify_bench_switch(request, candidates, index)
            if not self._worth_trying(request, candidates[index], refused_at):
                continue
            req = request if client is None else request.override(model=client)
            # DALTON-HOOK(oauth-dispatch): use a client already refreshed earlier in the turn;
            # on a 401 rebuild it once with a fresh token and retry the same model before
            # falling back, since the stored credential is usually fine.
            base = req.model
            current = self._current_client(base)
            if current is not base:
                req = req.override(model=current)
            if index > 0:  # DALTON-HOOK(model-fallback-identity)
                req = self._with_fallback_identity(req, request, name, req.model)
            oauth_refreshed = False
            attempts = 0
            in_capacity_backoff = False  # DALTON-HOOK(antigravity-capacity-retry)
            escalated = False
            stripped: list[str] = []
            while True:
                attempts += 1
                try:
                    with _answering(index):
                        response = await handler(req)
                    _refuse_unfinished(response)
                    if _channel_fb_eligible:  # DALTON-HOOK(quota-exhaustion)
                        self._channel_quota_fallback.record_model_answered(name)
                    return self._answered(response, name, index, request, stripped)
                except Exception as exc:
                    if in_capacity_backoff and _is_cancellation_or_turn_timeout(exc):  # DALTON-HOOK(antigravity-capacity-retry)
                        raise
                    if not oauth_refreshed and extract_status_code(exc) == 401:
                        oauth_refreshed = True
                        fresh = await self._refresh_oauth_client(base, req.model)
                        if fresh is not None:
                            self._emit_retry(name, attempts, exc, 401, 0.0)
                            req = req.override(model=fresh)
                            # The refreshed client starts its own count, so the
                            # one-retry rule for a stalled stream still applies.
                            attempts = 0
                            continue
                    status, recovery = self._decide(
                        exc, attempts, req, escalated=escalated
                    )
                    is_capacity_503 = _is_antigravity_capacity_error(exc)  # DALTON-HOOK(antigravity-capacity-retry)
                    # DALTON-HOOK(quota-exhaustion): a quota refusal whose
                    # reset horizon outlasts every backoff this run could wait
                    # gives up on the candidate now, however retryable a 429
                    # reads on its own, and the run benches it.
                    # DALTON-HOOK(antigravity-series): evaluate & freeze refusal once so
                    # initial error card, local bench, and Redis share one absolute reset.
                    now_epoch = time.time()
                    horizon, frozen_refusal, frozen_expires_at = self._evaluate_cooldown(
                        exc, now_epoch=now_epoch
                    )
                    benched = horizon is not None and horizon > self._retry_budget_s()
                    if benched:
                        recovery = None
                    if recovery is not None and is_capacity_503:  # DALTON-HOOK(antigravity-capacity-retry)
                        if not self._fits_capacity_retry_budget(
                            recovery.delay, capacity_wait_s
                        ):
                            recovery = None
                    if recovery is None:
                        if benched and frozen_refusal is not None:
                            try:
                                setattr(exc, "provider_refusal", frozen_refusal)
                            except Exception:
                                pass
                        records.append(_AttemptRecord(name, exc, status, attempts))
                        if benched:
                            await self._aremember_quota_exhausted(
                                name,
                                horizon,
                                exc,
                                req.model,
                                frozen_refusal=frozen_refusal,
                                frozen_expires_at=frozen_expires_at,
                                now_epoch=now_epoch,
                            )
                        try:  # DALTON-HOOK(credential-health): record account-ban 403 / exhausted capacity 503 and alert
                            from src.dalton.llm.credential_health import schedule_model_failure_health

                            schedule_model_failure_health(
                                exc,
                                client=req.model,
                                model_name=name,
                                capacity_retries_exhausted=is_capacity_503 and in_capacity_backoff,
                            )
                        except Exception:
                            pass
                        if self._hands_up(exc):
                            overflow = exc
                            refused_at = max(refused_at or 0, _window(req.model) or math.inf)
                        break
                    self._emit_retry(name, attempts, exc, status, recovery.delay)
                    if is_capacity_503:  # DALTON-HOOK(antigravity-capacity-retry)
                        in_capacity_backoff = True
                    if recovery.request is not None:
                        stripped = _stripped_ids(req.messages, recovery.request.messages)
                        req, escalated = recovery.request, True
                    elif recovery.delay > 0:
                        if is_capacity_503:  # DALTON-HOOK(antigravity-capacity-retry)
                            capacity_wait_s += recovery.delay
                        await asyncio.sleep(recovery.delay)
                    continue
            # DALTON-HOOK(budget-gate): do not initiate fallback when the budget lease is exhausted
            if self._credit_gate_exhausted():
                break
            # DALTON-HOOK(antigravity-capacity-retry): Antigravity 503 capacity errors never switch models.
            if records and _is_antigravity_capacity_error(records[-1].exc):
                break
            following = await self._anext_tried(request, candidates, index, refused_at)
            if following is not None:
                to_model, to_client = candidates[following]
                self._emit_fallback_once(
                    records[-1],
                    to_model,
                    to_client,
                    request,
                    from_is_primary=index == 0,
                )

        if overflow is not None:
            self._raise_overflow(records, overflow)

        # DALTON-HOOK(quota-exhaustion): on eligible channel human chat turns, switch to the
        # next admitted $0 subscription pool candidate when primary hit cooldown or terminal
        # quota/auth refusal (never on transient network/5xx errors or web turns).
        if _channel_fb_eligible and not self._credit_gate_exhausted() and candidates:
            primary_name, primary_cand_client = candidates[0]
            eff_primary = (
                request.model if primary_cand_client is None else primary_cand_client
            )
            primary_exc: Exception | None = records[0].exc if records else None
            if primary_exc is None and self._quota_exhausted:
                primary_scope = self._quota_scope_key(primary_name, eff_primary)
                remembered = self._quota_exhausted.get(primary_scope) or next(
                    iter(self._quota_exhausted.values())
                )
                primary_exc, _ = self._build_benched_refusal(primary_name, remembered)
            if primary_exc is not None:
                switched = await self._try_channel_quota_fallback(
                    request,
                    handler,
                    primary_name=primary_name,
                    primary_client=eff_primary,
                    primary_exc=primary_exc,
                    records=records,
                )
                if switched is not None:
                    return switched

        # DALTON-HOOK(quota-exhaustion): the quota-aware total-exhaustion
        # raise — see ``_raise_run_exhausted``.
        # DALTON-HOOK(antigravity-series): forward request and primary_skipped flag.
        return self._raise_run_exhausted(
            records, candidates, request, primary_skipped=primary_skipped
        )
