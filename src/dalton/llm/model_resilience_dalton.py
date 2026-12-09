"""Dalton extensions extracted from ``harness.agent.middleware.model_resilience``.

Pure extraction of Dalton-specific quota cooldown, Antigravity capacity retry,
channel subscription fallback, fallback identity, budget-gate, and credential
health helpers so the upstream ``model_resilience.py`` stays lean during syncs.

Dependency invariant: this module MUST NOT import
``harness.agent.middleware.model_resilience``; any upstream helpers/types
needed are passed in by the caller.
"""

from __future__ import annotations

import asyncio
import math
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, NamedTuple, NoReturn
from zoneinfo import ZoneInfo

import structlog
from langchain.agents.middleware.types import ModelCallResult, ModelRequest, ModelResponse

from src.llms.error_classification import (
    DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS,
    extract_status_code,
    has_streamed_output,
    model_call_has_emitted_output,
    quota_exhaustion_seconds,
    sdk_status_code,
    track_model_call_output,
)
from src.llms.model_identity import api_model_id, catalog_model, client_label
from src.llms.provider_compaction import is_compaction_request

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = structlog.get_logger(__name__)

_ERROR_SUMMARY_MAX_CHARS = 300

# Antigravity 503 capacity backoff bounds layered onto
# initial_delay / backoff_factor / max_delay (~5s, 15s, 30s; <= 60s total).
_ANTIGRAVITY_CAPACITY_MIN_INITIAL_DELAY = 5.0
_ANTIGRAVITY_CAPACITY_MIN_BACKOFF_FACTOR = 3.0
_ANTIGRAVITY_CAPACITY_MAX_STEP_DELAY = 30.0
_ANTIGRAVITY_CAPACITY_MAX_TOTAL_WAIT_S = 60.0


def _stamped(model: Any, key: str) -> str | None:
    """Read a stamped string metadata field from a model client."""
    metadata = getattr(model, "metadata", None)
    value = metadata.get(key) if isinstance(metadata, dict) else None
    return value if isinstance(value, str) and value else None


def _is_antigravity_capacity_error(exc: BaseException) -> bool:
    try:
        from src.dalton.llm.providers.antigravity.client import (
            is_antigravity_capacity_error,
        )

        return is_antigravity_capacity_error(exc)
    except Exception:
        return False


def _is_cancellation_or_turn_timeout(exc: BaseException) -> bool:
    try:
        from langgraph.errors import GraphBubbleUp, NodeCancelledError, NodeTimeoutError

        if isinstance(exc, (GraphBubbleUp, NodeCancelledError, NodeTimeoutError)):
            return True
    except Exception:
        pass
    return type(exc).__name__ == "TurnTimeLimitError"


_QUOTA_EXHAUSTED_REDIS_PREFIX = "dalton:quota_exhausted"
_HKT = ZoneInfo("Asia/Hong_Kong")

# Severity rank and atomic non-shortening / non-downgrading upsert for shared
# cooldown records so concurrent late responses never shorten or downgrade an
# active cooldown (e.g. overwriting `plan_limit` with `rate_limited`).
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
    -- format UTC ISO-8601 timestamp in Redis Lua without os.date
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
    -- distinguish genuine provider reset timestamps from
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
    -- keep refusal.until aligned when cooldown expires_at is extended,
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
    -- rank refusal severity inside atomic Lua upsert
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


def _cooldown_reason_rank(reason: str | None) -> int:
    return _COOLDOWN_REASON_RANK.get(reason or "", 0)


def _extract_cooldown_record_reason(data: Any) -> str | None:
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


def _extract_exc_refusal_reason(exc: BaseException) -> str | None:
    attached = getattr(exc, "provider_refusal", None)
    if attached is not None and isinstance(getattr(attached, "reason", None), str):
        return attached.reason
    from src.llms.provider_errors import read_refusal

    ref = read_refusal(exc)
    return ref.reason if ref is not None else None


def _parse_stored_provider_reset_at(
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


def _extract_payload_provider_reset_at(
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


def _extract_exc_provider_reset_state(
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

    extracted = extract_provider_reset_at(
        exc, read_refusal(exc), now_epoch=now
    )
    if extracted is not None:
        return extracted, False
    return None, True


def _sync_refusal_dict_until(
    payload: dict[str, Any], expires_at: float
) -> None:
    """Keep embedded ``refusal.until`` aligned when a cooldown record's ``expires_at`` is extended.

    Never fabricates ``refusal.until`` when the record has no provider-reported reset time.
    """
    if _extract_payload_provider_reset_at(payload) is None:
        return
    ref = payload.get("refusal")
    if not isinstance(ref, dict):
        return
    if ref.get("until") is not None or ref.get("reason") == "plan_limit":
        updated_ref = dict(ref)
        updated_ref["until"] = datetime.fromtimestamp(expires_at, tz=timezone.utc).isoformat()
        payload["refusal"] = updated_ref


def _with_synced_refusal_until(
    refusal: Any, expires_at: float
) -> Any:
    """Return ``refusal`` with ``until`` advanced to ``expires_at`` when cooldown is extended."""
    from src.llms.provider_errors import ProviderRefusal

    if not isinstance(refusal, ProviderRefusal):
        return refusal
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


def _merge_quota_redis_payload(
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


def quota_redis_key(
    name: str,
    client: Any,
    *,
    user_id: str | None = None,
) -> str | None:
    """Coordination key scoped by credential owner, provider, vendor/model, and subscription account."""
    if client is None:
        return None
    from src.dalton.credentials import credential_user_id
    from src.dalton.llm.antigravity_series import quota_cooldown_target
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
    scope_kind, target = quota_cooldown_target(provider, model_id, is_custom=is_custom)
    base = f"{_QUOTA_EXHAUSTED_REDIS_PREFIX}:{cred_user}:{provider}:{scope_kind}:{target}"
    return f"{base}:{cred_id}" if cred_id else base


def format_quota_cooldown_message(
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


def _format_cooldown_refusal_message(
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


async def check_oauth_quota_cooldown_info(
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


async def check_oauth_quota_cooldown(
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


class _RemoteQuotaExhaustedError(RuntimeError):
    """Refusal placeholder reconstructed from Redis or shared cooldown state."""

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
        self._dalton_provider_reset_at = provider_reset_at
        self._dalton_reset_at_synthetic = bool(reset_at_synthetic)


def _stable_lane(namespace: str) -> str:
    """The stable lane of a checkpoint namespace: everything after the last
    ``NS_SEP`` — the per-execution segment — dropped.
    """
    from langgraph.constants import NS_SEP

    return NS_SEP.join(namespace.split(NS_SEP)[:-1])


# ---------------------------------------------------------------------------
# Extracted ModelResilienceMiddleware Dalton helpers
# ---------------------------------------------------------------------------

_EXPLICIT_SUBSCRIPTION_QUOTA_PHRASES: tuple[str, ...] = (
    "subscription quota",
    "quota exhausted",
    "usage window resets",
    "your usage window",
)


def with_fallback_identity(
    mw: Any,
    req: ModelRequest,
    original_request: ModelRequest,
    fallback_name: str,
    fallback_client: Any,
) -> ModelRequest:
    """Attach a request-only note on fallback calls so the model knows its own identity."""
    from harness.agent.middleware.thinking_binding import binds_reasoning
    from harness.agent.middleware.utils import append_to_system_message

    if not hasattr(req, "system_message") or binds_reasoning(fallback_client):
        return req
    primary_label = (
        client_label(original_request.model, mw._catalog_name(original_request))
        or mw._primary_display_name(original_request)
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


def turn_deadline_remaining_s() -> float | None:
    """Seconds left until the run's wall-clock deadline, or None when untimed."""
    try:
        from langgraph.config import get_config
        from harness.agent.middleware.runtime_context.turn import TURN_DEADLINE_KEY

        configurable = get_config().get("configurable") or {}
    except Exception:
        return None
    deadline = configurable.get(TURN_DEADLINE_KEY)
    if isinstance(deadline, (int, float)) and not isinstance(deadline, bool):
        return float(deadline) - time.time()
    return None


def fits_capacity_retry_budget(mw: Any, delay: float, waited_s: float) -> bool:
    """Whether another Antigravity 503 backoff fits inside the 60s wait cap and turn deadline."""
    remaining_wait_s = _ANTIGRAVITY_CAPACITY_MAX_TOTAL_WAIT_S - waited_s
    if remaining_wait_s <= 0 or delay > remaining_wait_s:
        return False
    remaining_s = mw._turn_deadline_remaining_s()
    if remaining_s is not None and (remaining_s <= 0 or delay >= remaining_s):
        return False
    return True


def build_benched_refusal(
    mw: Any, primary_name: str, remembered: tuple[float, Exception]
) -> tuple[Exception, int | None]:
    """Build the refusal raised when ``primary_name`` was skipped on cooldown."""
    from src.llms.provider_errors import ProviderRefusal

    refills_at_mono, orig_exc = remembered
    status = extract_status_code(orig_exc)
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
    frozen_refusal, expires_at = mw._freeze_cooldown_refusal(orig_exc, remaining_s)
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


def raise_run_exhausted(
    mw: Any,
    records: list[Any],
    candidates: list[tuple[str, Any | None]],
    request: ModelRequest,
    *,
    attempt_record_cls: Any,
    primary_skipped: bool | None = None,
    raised: Exception | None = None,
) -> NoReturn:
    """The total-exhaustion raise, quota-aware."""
    if not records and mw._quota_exhausted and candidates:
        primary_name, primary_client = candidates[0]
        eff_primary = request.model if primary_client is None else primary_client
        primary_scope = mw._quota_scope_key(primary_name, eff_primary)
        remembered = mw._quota_exhausted.get(primary_scope)
        if remembered is None:
            remembered = next(iter(mw._quota_exhausted.values()))
        refusal, status = mw._build_benched_refusal(primary_name, remembered)
        primary = attempt_record_cls(primary_name, refusal, status, 0)
        return mw._raise_exhausted([primary])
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
            primary_scope = mw._quota_scope_key(primary_name, eff_primary)
            benched = mw._quota_exhausted.get(primary_scope)
            if benched is not None and mw._quota_skipped(primary_name, eff_primary):
                refusal, status = mw._build_benched_refusal(primary_name, benched)
                primary = attempt_record_cls(primary_name, refusal, status, 0)
                return mw._raise_exhausted([primary, *records], raised)
    return mw._raise_exhausted(records, raised)


def credit_gate_exhausted() -> bool:
    from harness.agent.middleware.credit_gate import current_credit_gate

    gate = current_credit_gate.get()
    if gate is None:
        return False
    lease = gate.lease
    return bool(lease.should_stop(lease.spend()))


def quota_horizon_s(exc: Exception) -> float | None:
    try:
        return quota_exhaustion_seconds(exc)
    except Exception:
        return None


def classify_dalton_override(exc: Exception) -> tuple[int | None, bool] | None:
    """Dalton overrides applied before upstream ``_classify``."""
    if _is_antigravity_capacity_error(exc):
        return 503, not (
            has_streamed_output(exc) or model_call_has_emitted_output()
        )
    real_status = sdk_status_code(exc)
    if isinstance(real_status, int) and 500 <= real_status < 600:
        return real_status, True
    return None


def is_confirmed_subscription_quota(
    exc: BaseException, orig_refusal: Any
) -> bool:
    """True only when ``exc`` explicitly identifies a subscription quota/plan limit."""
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
            for phrase in _EXPLICIT_SUBSCRIPTION_QUOTA_PHRASES
        ):
            return True
    return False


def freeze_cooldown_refusal(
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

    if is_confirmed_subscription_quota(exc, orig_refusal):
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


def parse_provider_reset_value(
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
        return None


def extract_provider_reset_at(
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
                parsed_hdr = parse_provider_reset_value(
                    headers.get(hdr), now_epoch
                )
                if parsed_hdr is not None:
                    candidates.append(parsed_hdr)
        parsed_reset = parse_provider_reset_value(
            _extract_resets_at_raw(current), now_epoch
        )
        if parsed_reset is not None:
            candidates.append(parsed_reset)
    return max(candidates) if candidates else None


def evaluate_cooldown(
    mw: Any, exc: Exception, *, now_epoch: float | None = None
) -> tuple[float | None, Any, float | None]:
    """Evaluate cooldown horizon and freeze classification/reset once on first receipt."""
    from src.llms import provider_errors as _pe

    real_status = sdk_status_code(exc)
    if isinstance(real_status, int) and 500 <= real_status < 600:
        return None, None, None

    now = time.time() if now_epoch is None else now_epoch
    pe_now = _pe.datetime.now(timezone.utc)
    orig_refusal = _pe.read_refusal(exc)
    horizon = mw._quota_horizon_s(exc)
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
    frozen_refusal, frozen_expires_at = mw._freeze_cooldown_refusal(
        exc, horizon, now_epoch=now, orig_refusal=orig_refusal
    )
    provider_reset_dt = mw._extract_provider_reset_at(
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


def serialize_provider_refusal(refusal: Any) -> dict[str, Any] | None:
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


def deserialize_provider_refusal(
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


def apply_remote_quota_state(
    mw: Any, scope_key: str, name: str, data: Any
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
    raw_refusal = data.get("refusal")
    provider_reset_dt = _extract_payload_provider_reset_at(data)
    has_provider_reset = provider_reset_dt is not None
    legacy_unstructured = (
        "provider_reset_at" not in data
        and not isinstance(raw_refusal, dict)
        and isinstance(expires_at, (int, float))
    )
    provider_refusal = mw._deserialize_provider_refusal(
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
    mw._remember_quota_exhausted_local(
        scope_key,
        remaining,
        refusal,
        frozen_refusal=provider_refusal,
        frozen_expires_at=exp_ts,
    )
    return True


def build_quota_redis_payload(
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
    if frozen_refusal is None:
        frozen_refusal, computed_exp = freeze_cooldown_refusal(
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
            provider_reset_dt = extract_provider_reset_at(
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
    refusal_data = serialize_provider_refusal(frozen_refusal)
    if refusal_data is not None:
        if provider_reset_dt is None:
            refusal_data.pop("until", None)
        else:
            refusal_data["until"] = provider_reset_dt.isoformat()
        payload["refusal"] = refusal_data
    return ttl_s, payload


def run_sync_cache_call(coro_fn: Callable[[], Awaitable[Any]]) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_fn())
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(coro_fn())).result(timeout=2.0)


def sync_redis_get(mw: Any, redis_key: str) -> Any:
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
    return mw._run_sync_cache_call(lambda: cache.get(redis_key))


def sync_redis_set(
    mw: Any,
    redis_key: str,
    payload: dict[str, Any],
    ttl_s: int,
    *,
    now_epoch: float | None = None,
) -> None:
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
    existing = mw._run_sync_cache_call(lambda: cache.get(redis_key))
    merged = _merge_quota_redis_payload(existing, payload, ttl_s, now)
    if merged is None:
        return
    eff_ttl_s, eff_payload = merged
    mw._run_sync_cache_call(lambda: cache.set(redis_key, eff_payload, ttl=eff_ttl_s))


def quota_skipped(mw: Any, name: str, client: Any = None) -> bool:
    """Whether ``name`` (or its cooldown scope) is benched locally or in Redis."""
    scope_key = mw._quota_scope_key(name, client)
    if mw._local_quota_skipped(scope_key):
        return True
    redis_key = mw._quota_redis_key(name, client)
    if redis_key is None:
        return False
    try:
        data = mw._sync_redis_get(redis_key)
    except Exception as err:
        logger.debug(
            "[ModelResilience] Redis sync quota read unavailable, using local state",
            key=redis_key,
            error=str(err),
        )
        return False
    return mw._apply_remote_quota_state(scope_key, name, data)


async def aquota_skipped(mw: Any, name: str, client: Any = None) -> bool:
    """Check both local memory and Redis advisory quota state (fails open to local)."""
    scope_key = mw._quota_scope_key(name, client)
    if mw._local_quota_skipped(scope_key):
        return True
    redis_key = mw._quota_redis_key(name, client)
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
    return mw._apply_remote_quota_state(scope_key, name, data)


def remember_quota_exhausted_local(
    mw: Any,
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
    benched = mw._quota_exhausted.get(scope_key)
    if benched is not None and now_mono < benched[0]:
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
            mw._quota_exhausted[scope_key] = (incoming_mono, updated_existing)
            return
        if incoming_rank == existing_rank and incoming_mono <= existing_mono:
            return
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
        mw._quota_exhausted[scope_key] = (eff_mono, cached)
        return
    mw._quota_exhausted[scope_key] = (incoming_mono, cached)


def remember_quota_exhausted(
    mw: Any,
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
        frozen_refusal, frozen_expires_at = mw._freeze_cooldown_refusal(
            exc, horizon, now_epoch=now
        )
    scope_key = mw._quota_scope_key(name, client)
    mw._remember_quota_exhausted_local(
        scope_key,
        horizon,
        exc,
        frozen_refusal=frozen_refusal,
        frozen_expires_at=frozen_expires_at,
        now_epoch=now,
    )
    redis_key = mw._quota_redis_key(name, client)
    if redis_key is None:
        return
    ttl_s, payload = mw._build_quota_redis_payload(
        name,
        horizon,
        exc,
        frozen_refusal=frozen_refusal,
        frozen_expires_at=frozen_expires_at,
        now_epoch=now,
    )
    try:
        mw._sync_redis_set(redis_key, payload, ttl_s, now_epoch=now)
    except Exception as err:
        logger.debug(
            "[ModelResilience] Redis sync quota write unavailable, keeping local state only",
            key=redis_key,
            error=str(err),
        )


async def aremember_quota_exhausted(
    mw: Any,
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
        frozen_refusal, frozen_expires_at = mw._freeze_cooldown_refusal(
            exc, horizon, now_epoch=now
        )
    scope_key = mw._quota_scope_key(name, client)
    mw._remember_quota_exhausted_local(
        scope_key,
        horizon,
        exc,
        frozen_refusal=frozen_refusal,
        frozen_expires_at=frozen_expires_at,
        now_epoch=now,
    )
    redis_key = mw._quota_redis_key(name, client)
    if redis_key is None:
        return
    ttl_s, payload = mw._build_quota_redis_payload(
        name,
        horizon,
        exc,
        frozen_refusal=frozen_refusal,
        frozen_expires_at=frozen_expires_at,
        now_epoch=now,
    )
    try:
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


async def anext_tried(
    mw: Any,
    request: ModelRequest,
    candidates: list[tuple[str, Any | None]],
    index: int,
    refused_at: float | None,
) -> int | None:
    for j in range(index + 1, len(candidates)):
        cand_name, cand_client = candidates[j]
        effective = request.model if cand_client is None else cand_client
        if not await mw._aquota_skipped(cand_name, effective) and mw._worth_trying(
            request, candidates[j], refused_at
        ):
            return j
    return None


def current_lane() -> str:
    """Which lane this call runs on: the main graph, or the subagent namespace."""
    try:
        from langgraph.config import get_config

        namespace = (
            get_config().get("configurable") or {}
        ).get("checkpoint_ns") or ""
        return _stable_lane(namespace)
    except Exception:
        return ""


def emit_fallback_once(
    mw: Any,
    record: Any,
    to_model: str,
    to_client: Any,
    request: ModelRequest,
    *,
    from_is_primary: bool,
) -> None:
    """``_emit_fallback`` behind the run's once-per-lane-per-switch guard."""
    key = (mw._lane(), record.model, to_model)
    if key in mw._quota_notified:
        return
    mw._quota_notified.add(key)
    mw._emit_fallback(
        record, to_model, to_client, request, from_is_primary=from_is_primary
    )


def notify_bench_switch(
    mw: Any,
    request: ModelRequest,
    candidates: list[tuple[str, Any | None]],
    index: int,
    *,
    attempt_record_cls: Any,
) -> None:
    """The fallback notice for a switch the bench itself made."""
    benched_name: str | None = None
    benched_eff_client: Any = None
    for name, cand_client in candidates[:index]:
        eff_client = request.model if cand_client is None else cand_client
        if mw._quota_skipped(name, eff_client):
            benched_name = name
            benched_eff_client = eff_client
            break
    if benched_name is None:
        return
    benched_scope = mw._quota_scope_key(benched_name, benched_eff_client)
    remembered = mw._quota_exhausted.get(benched_scope)
    if remembered is None:
        return
    to_name, to_client = candidates[index]
    mw._emit_fallback_once(
        attempt_record_cls(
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


def record_model_failure_health(
    exc: Exception,
    *,
    client: Any,
    model_name: str,
    capacity_retries_exhausted: bool,
) -> None:
    """Record account-ban 403 / exhausted capacity 503 and alert (best-effort)."""
    try:
        from src.dalton.llm.credential_health import schedule_model_failure_health

        schedule_model_failure_health(
            exc,
            client=client,
            model_name=model_name,
            capacity_retries_exhausted=capacity_retries_exhausted,
        )
    except Exception:
        pass


async def _acall_single_candidate_inner(
    mw: Any,
    *,
    request: ModelRequest,
    handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    name: str,
    client: Any,
    index: int,
    answering_ctx: Callable[[int], Any],
    refuse_unfinished: Callable[[Any], None],
    stripped_ids: Callable[[Any, Any], list[str]],
    attempt_record_cls: Any,
) -> tuple[ModelCallResult | None, Any | None]:
    req = request.override(model=client)
    base = req.model
    current = mw._current_client(base)
    if current is not base:
        req = req.override(model=current)
    if index > 0:
        req = mw._with_fallback_identity(req, request, name, req.model)
    oauth_refreshed = False
    attempts = 0
    capacity_wait_s = 0.0
    in_capacity_backoff = False
    escalated = False
    stripped: list[str] = []
    while True:
        attempts += 1
        try:
            with answering_ctx(index):
                response = await handler(req)
            refuse_unfinished(response)
            return mw._answered(response, name, index, request, stripped), None
        except Exception as exc:
            if in_capacity_backoff and _is_cancellation_or_turn_timeout(exc):
                raise
            if not oauth_refreshed and extract_status_code(exc) == 401:
                oauth_refreshed = True
                fresh = await mw._refresh_oauth_client(base, req.model)
                if fresh is not None:
                    mw._emit_retry(name, attempts, exc, 401, 0.0)
                    req = req.override(model=fresh)
                    attempts = 0
                    continue
            status, recovery = mw._decide(
                exc, attempts, req, escalated=escalated
            )
            is_capacity_503 = _is_antigravity_capacity_error(exc)
            now_epoch = time.time()
            horizon, frozen_refusal, frozen_expires_at = mw._evaluate_cooldown(
                exc, now_epoch=now_epoch
            )
            benched = horizon is not None and horizon > mw._retry_budget_s()
            if benched:
                recovery = None
            if recovery is not None and is_capacity_503:
                if not mw._fits_capacity_retry_budget(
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
                    await mw._aremember_quota_exhausted(
                        name,
                        horizon,
                        exc,
                        req.model,
                        frozen_refusal=frozen_refusal,
                        frozen_expires_at=frozen_expires_at,
                        now_epoch=now_epoch,
                    )
                record_model_failure_health(
                    exc,
                    client=req.model,
                    model_name=name,
                    capacity_retries_exhausted=is_capacity_503 and in_capacity_backoff,
                )
                return None, attempt_record_cls(name, exc, status, attempts)
            mw._emit_retry(name, attempts, exc, status, recovery.delay)
            if is_capacity_503:
                in_capacity_backoff = True
            if recovery.request is not None:
                stripped = stripped_ids(req.messages, recovery.request.messages)
                req, escalated = recovery.request, True
            elif recovery.delay > 0:
                if is_capacity_503:
                    capacity_wait_s += recovery.delay
                await asyncio.sleep(recovery.delay)
            continue


async def acall_single_candidate(
    mw: Any,
    *,
    request: ModelRequest,
    handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    name: str,
    client: Any,
    index: int,
    answering_ctx: Callable[[int], Any],
    refuse_unfinished: Callable[[Any], None],
    stripped_ids: Callable[[Any, Any], list[str]],
    attempt_record_cls: Any,
) -> tuple[ModelCallResult | None, Any | None]:
    """Run one fallback candidate through OAuth 401 refresh, transient retry, and cooldown benching."""
    with track_model_call_output(reuse_existing=True):
        return await _acall_single_candidate_inner(
            mw,
            request=request,
            handler=handler,
            name=name,
            client=client,
            index=index,
            answering_ctx=answering_ctx,
            refuse_unfinished=refuse_unfinished,
            stripped_ids=stripped_ids,
            attempt_record_cls=attempt_record_cls,
        )


async def try_channel_quota_fallback(
    mw: Any,
    request: ModelRequest,
    handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    *,
    primary_name: str,
    primary_client: Any,
    primary_exc: Exception,
    records: list[Any],
    attempt_record_cls: Any,
    initial_tried: set[str] | None = None,
) -> ModelCallResult | None:
    """Try admitted ``$0`` subscription pool candidates for an eligible channel chat turn."""
    controller = mw._channel_quota_fallback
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
        if await mw._aquota_skipped(cand_name, cand_client):
            cand_scope = mw._quota_scope_key(cand_name, cand_client)
            remembered = mw._quota_exhausted.get(cand_scope)
            current_name = cand_name
            current_client = cand_client
            if remembered is not None:
                benched_exc, _ = mw._build_benched_refusal(cand_name, remembered)
                if is_quota_or_auth_switch_trigger(benched_exc):
                    trigger_exc = benched_exc
            continue
        ans, failed_rec = await mw._acall_single_candidate(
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
            mw._emit_fallback_once(
                attempt_record_cls(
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
            if mw._credit_gate_exhausted() or mw._hands_up(failed_rec.exc):
                return None
            if _is_antigravity_capacity_error(failed_rec.exc):
                return None
            if is_quota_or_auth_switch_trigger(failed_rec.exc):
                current_name = cand_name
                current_client = cand_client
                trigger_exc = failed_rec.exc
                continue
            return None


def is_channel_fallback_eligible(
    mw: Any, request: ModelRequest, *, as_sent_active: bool
) -> bool:
    return (
        mw._channel_quota_fallback is not None
        and mw._lane() == ""
        and not is_compaction_request(request.model_settings)
        and not as_sent_active
        and not mw._credit_gate_exhausted()
    )


async def run_active_channel_fallback(
    mw: Any,
    request: ModelRequest,
    handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    candidates: list[tuple[str, Any | None]],
    records: list[Any],
    *,
    attempt_record_cls: Any,
) -> ModelCallResult | None:
    """Continue on the active mid-turn ``$0`` subscription fallback candidate."""
    active_name, active_client = mw._channel_quota_fallback.active_candidate
    active_exc: Exception | None = None
    if await mw._aquota_skipped(active_name, active_client):
        active_scope = mw._quota_scope_key(active_name, active_client)
        remembered = mw._quota_exhausted.get(active_scope)
        if remembered is not None:
            active_exc, _ = mw._build_benched_refusal(active_name, remembered)
        else:
            from src.llms.provider_errors import ProviderRefusal

            active_exc = _RemoteQuotaExhaustedError(
                f"{active_name} 订阅额度冷却中",
                429,
                provider_refusal=ProviderRefusal("plan_limit"),
                reset_at_synthetic=True,
            )
    else:
        ans, failed_rec = await mw._acall_single_candidate(
            request=request,
            handler=handler,
            name=active_name,
            client=active_client,
            index=1,
        )
        if ans is not None:
            mw._channel_quota_fallback.record_model_answered(active_name)
            return ans
        if failed_rec is not None:
            records.append(failed_rec)
            active_exc = failed_rec.exc

    if active_exc is not None:
        if not mw._hands_up(active_exc) and not mw._credit_gate_exhausted():
            switched = await mw._try_channel_quota_fallback(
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
        if mw._hands_up(active_exc):
            mw._raise_overflow(records, active_exc)
        if not records:
            records.append(
                attempt_record_cls(
                    active_name,
                    active_exc,
                    extract_status_code(active_exc),
                    0,
                )
            )
        return mw._raise_run_exhausted(
            records,
            candidates,
            request,
            raised=(
                active_exc if _is_antigravity_capacity_error(active_exc) else None
            ),
        )
    return None


async def maybe_switch_channel_quota_fallback(
    mw: Any,
    request: ModelRequest,
    handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    candidates: list[tuple[str, Any | None]],
    records: list[Any],
) -> ModelCallResult | None:
    """Switch to the next admitted ``$0`` subscription pool candidate on eligible channel turns."""
    if mw._credit_gate_exhausted() or not candidates:
        return None
    primary_name, primary_cand_client = candidates[0]
    eff_primary = (
        request.model if primary_cand_client is None else primary_cand_client
    )
    primary_exc: Exception | None = records[0].exc if records else None
    if primary_exc is None and mw._quota_exhausted:
        primary_scope = mw._quota_scope_key(primary_name, eff_primary)
        remembered = mw._quota_exhausted.get(primary_scope) or next(
            iter(mw._quota_exhausted.values())
        )
        primary_exc, _ = mw._build_benched_refusal(primary_name, remembered)
    if primary_exc is not None:
        return await mw._try_channel_quota_fallback(
            request,
            handler,
            primary_name=primary_name,
            primary_client=eff_primary,
            primary_exc=primary_exc,
            records=records,
        )
    return None


class DaltonUpstream(NamedTuple):
    """Upstream helpers of ``model_resilience`` the Dalton methods build on,
    handed in by the middleware class (this module never imports it)."""

    attempt_record_cls: Any
    answering_ctx: Any
    refuse_unfinished: Any
    stripped_ids: Any


class DaltonResilienceMixin:
    """Dalton methods of ``ModelResilienceMiddleware``: OAuth client refresh,
    fallback identity, Antigravity capacity budget, quota cooldown (local and
    Redis) and channel subscription fallback. The upstream class inherits it
    and supplies ``_dalton_upstream`` (read at call time, so a patch on the
    upstream module's helpers still applies) and ``_quota_redis_key``; the
    upstream retry loop calls these."""

    def _dalton_init_state(self, *, user_id: str | None, channel_quota_fallback: Any) -> None:
        self.user_id = user_id
        # Optional per-turn channel chat $0 subscription fallback controller.
        self._channel_quota_fallback = channel_quota_fallback
        # Clients rebuilt after a mid-turn 401, keyed by the id of the client
        # they replace (kept alongside, so the id cannot be reused). Lives on
        # this per-build instance only; every later call of the turn uses the
        # fresh one.
        self._oauth_replacements: dict[int, tuple[Any, Any]] = {}
        # Candidates this run has judged out of quota — a 402 balance refusal
        # or a quota 429 whose reset outlasts every backoff — as
        # ``name -> (refills_at_monotonic, refusal)``. Instance state, like the
        # OAuth replacements above: the instance is built per turn and shared
        # with its subagents, so the memory lasts exactly one run and crosses
        # no process boundary. A named horizon re-admits the candidate once it
        # has elapsed, so a short Retry-After never benches a model for a
        # whole turn.
        self._quota_exhausted: dict[str, tuple[float, Exception]] = {}
        # (lane, benched, switched-to) pairs a bench-driven switch has already
        # announced this run.
        self._quota_notified: set[tuple[str, str, str]] = set()

    def _current_client(self, client: Any) -> Any:
        hit = self._oauth_replacements.get(id(client))
        return hit[1] if hit is not None and hit[0] is client else client

    async def _refresh_oauth_client(self, base: Any, failed: Any) -> Any | None:
        from src.dalton.llm.oauth_refresh import rebuild_oauth_client

        fresh = await rebuild_oauth_client(failed)
        if fresh is not None:
            self._oauth_replacements[id(base)] = (base, fresh)
        return fresh

    def _with_fallback_identity(
        self,
        req: ModelRequest,
        original_request: ModelRequest,
        fallback_name: str,
        fallback_client: Any,
    ) -> ModelRequest:
        return with_fallback_identity(self, req, original_request, fallback_name, fallback_client)

    @staticmethod
    def _turn_deadline_remaining_s() -> float | None:
        return turn_deadline_remaining_s()

    def _fits_capacity_retry_budget(self, delay: float, waited_s: float) -> bool:
        return fits_capacity_retry_budget(self, delay, waited_s)

    def _build_benched_refusal(
        self, primary_name: str, remembered: tuple[float, Exception]
    ) -> tuple[Exception, int | None]:
        return build_benched_refusal(self, primary_name, remembered)

    def _raise_run_exhausted(
        self,
        records: list[Any],
        candidates: list[tuple[str, Any | None]],
        request: ModelRequest,
        *,
        primary_skipped: bool | None = None,
        raised: Exception | None = None,
    ) -> NoReturn:
        return raise_run_exhausted(
            self,
            records,
            candidates,
            request,
            attempt_record_cls=self._dalton_upstream.attempt_record_cls,
            primary_skipped=primary_skipped,
            raised=raised,
        )

    @staticmethod
    def _credit_gate_exhausted() -> bool:
        return credit_gate_exhausted()

    def _retry_budget_s(self) -> float:
        """The whole backoff this middleware could wait out on one candidate,
        without jitter — the yardstick a quota reset horizon is weighed
        against."""
        return sum(
            min(self.initial_delay * (self.backoff_factor**i), self.max_delay)
            for i in range(self.max_retries)
        )

    def _quota_horizon_s(self, exc: Exception) -> float | None:
        return quota_horizon_s(exc)

    def _local_quota_skipped(self, scope_key: str) -> bool:
        """Whether ``scope_key`` is still benched locally in this middleware instance."""
        benched = self._quota_exhausted.get(scope_key)
        return benched is not None and time.monotonic() < benched[0]

    _EXPLICIT_SUBSCRIPTION_QUOTA_PHRASES = _EXPLICIT_SUBSCRIPTION_QUOTA_PHRASES

    @staticmethod
    def _is_confirmed_subscription_quota(exc: BaseException, orig_refusal: Any) -> bool:
        return is_confirmed_subscription_quota(exc, orig_refusal)

    @staticmethod
    def _freeze_cooldown_refusal(
        exc: Exception,
        horizon: float,
        *,
        now_epoch: float | None = None,
        orig_refusal: Any = None,
    ) -> tuple[Any, float | None]:
        return freeze_cooldown_refusal(
            exc, horizon, now_epoch=now_epoch, orig_refusal=orig_refusal
        )

    @staticmethod
    def _parse_provider_reset_value(raw: Any, now_epoch: float) -> Any:
        return parse_provider_reset_value(raw, now_epoch)

    @staticmethod
    def _extract_provider_reset_at(
        exc: BaseException, orig_refusal: Any, *, now_epoch: float
    ) -> Any:
        return extract_provider_reset_at(exc, orig_refusal, now_epoch=now_epoch)

    def _evaluate_cooldown(
        self, exc: Exception, *, now_epoch: float | None = None
    ) -> tuple[float | None, Any, float | None]:
        return evaluate_cooldown(self, exc, now_epoch=now_epoch)

    @staticmethod
    def _serialize_provider_refusal(refusal: Any) -> dict[str, Any] | None:
        return serialize_provider_refusal(refusal)

    @staticmethod
    def _deserialize_provider_refusal(
        raw: Any,
        *,
        status_code: int | None,
        expires_at: float | None,
    ) -> Any:
        return deserialize_provider_refusal(
            raw, status_code=status_code, expires_at=expires_at
        )

    def _apply_remote_quota_state(self, scope_key: str, name: str, data: Any) -> bool:
        return apply_remote_quota_state(self, scope_key, name, data)

    @staticmethod
    def _build_quota_redis_payload(
        name: str,
        horizon: float,
        exc: Exception,
        *,
        frozen_refusal: Any = None,
        frozen_expires_at: float | None = None,
        now_epoch: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        return build_quota_redis_payload(
            name,
            horizon,
            exc,
            frozen_refusal=frozen_refusal,
            frozen_expires_at=frozen_expires_at,
            now_epoch=now_epoch,
        )

    @staticmethod
    def _run_sync_cache_call(coro_fn: Callable[[], Awaitable[Any]]) -> Any:
        return run_sync_cache_call(coro_fn)

    def _sync_redis_get(self, redis_key: str) -> Any:
        return sync_redis_get(self, redis_key)

    def _sync_redis_set(
        self,
        redis_key: str,
        payload: dict[str, Any],
        ttl_s: int,
        *,
        now_epoch: float | None = None,
    ) -> None:
        return sync_redis_set(self, redis_key, payload, ttl_s, now_epoch=now_epoch)

    def _quota_skipped(self, name: str, client: Any = None) -> bool:
        return quota_skipped(self, name, client)

    def _quota_scope_key(self, name: str, client: Any = None) -> str:
        """Unified local/Redis cooldown scope key; falls back to ``local:model:<name>``."""
        redis_key = self._quota_redis_key(name, client)
        return redis_key if redis_key is not None else f"local:model:{name}"

    async def _aquota_skipped(self, name: str, client: Any = None) -> bool:
        return await aquota_skipped(self, name, client)

    def _remember_quota_exhausted_local(
        self,
        scope_key: str,
        horizon: float,
        exc: Exception,
        *,
        frozen_refusal: Any = None,
        frozen_expires_at: float | None = None,
        now_epoch: float | None = None,
    ) -> None:
        return remember_quota_exhausted_local(
            self,
            scope_key,
            horizon,
            exc,
            frozen_refusal=frozen_refusal,
            frozen_expires_at=frozen_expires_at,
            now_epoch=now_epoch,
        )

    def _remember_quota_exhausted(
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
        return remember_quota_exhausted(
            self,
            name,
            horizon,
            exc,
            client,
            frozen_refusal=frozen_refusal,
            frozen_expires_at=frozen_expires_at,
            now_epoch=now_epoch,
        )

    async def _aremember_quota_exhausted(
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
        return await aremember_quota_exhausted(
            self,
            name,
            horizon,
            exc,
            client,
            frozen_refusal=frozen_refusal,
            frozen_expires_at=frozen_expires_at,
            now_epoch=now_epoch,
        )

    async def _anext_tried(
        self,
        request: ModelRequest,
        candidates: list[tuple[str, Any | None]],
        index: int,
        refused_at: float | None,
    ) -> int | None:
        return await anext_tried(self, request, candidates, index, refused_at)

    def _lane(self) -> str:
        return current_lane()

    def _emit_fallback_once(
        self,
        record: Any,
        to_model: str,
        to_client: Any,
        request: ModelRequest,
        *,
        from_is_primary: bool,
    ) -> None:
        return emit_fallback_once(
            self, record, to_model, to_client, request, from_is_primary=from_is_primary
        )

    def _notify_bench_switch(
        self,
        request: ModelRequest,
        candidates: list[tuple[str, Any | None]],
        index: int,
    ) -> None:
        return notify_bench_switch(
            self,
            request,
            candidates,
            index,
            attempt_record_cls=self._dalton_upstream.attempt_record_cls,
        )

    async def _acall_single_candidate(
        self,
        *,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
        name: str,
        client: Any,
        index: int,
    ) -> tuple[ModelCallResult | None, Any | None]:
        upstream = self._dalton_upstream
        return await acall_single_candidate(
            self,
            request=request,
            handler=handler,
            name=name,
            client=client,
            index=index,
            answering_ctx=upstream.answering_ctx,
            refuse_unfinished=upstream.refuse_unfinished,
            stripped_ids=upstream.stripped_ids,
            attempt_record_cls=upstream.attempt_record_cls,
        )

    async def _try_channel_quota_fallback(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
        *,
        primary_name: str,
        primary_client: Any,
        primary_exc: Exception,
        records: list[Any],
        initial_tried: set[str] | None = None,
    ) -> ModelCallResult | None:
        return await try_channel_quota_fallback(
            self,
            request,
            handler,
            primary_name=primary_name,
            primary_client=primary_client,
            primary_exc=primary_exc,
            records=records,
            attempt_record_cls=self._dalton_upstream.attempt_record_cls,
            initial_tried=initial_tried,
        )


def scrub_error_text(text: str) -> str:
    """Fallback error text with credentials scrubbed, for logs and checkpoints."""
    try:
        from src.utils.error_text import sanitize_error_text

        return sanitize_error_text(text)
    except Exception:
        return text
