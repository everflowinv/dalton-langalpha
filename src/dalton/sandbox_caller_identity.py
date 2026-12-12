"""Per-call caller identity for sandbox code jobs (B5).

The researchdata bridge stamps every AlphaEngine call it serves into a usage
ledger and enforces per-caller concurrency / automation priority, keyed by who
asked for it. The only hop that knows the caller is the tool call itself (its
``RunnableConfig``); the job's environment is composed deep inside the sandbox
layer, which is generic upstream code with no notion of a user. The identity
therefore rides a ``ContextVar`` — the same pattern ``ProjectContext`` uses for
the workspace folder — set around the code/bash run and read where the job's
env is built.

Because sandbox code can mutate its own environment and request headers, the
backend signs ``{user, workspace, thread, run_origin, exp}`` into an opaque
HMAC-SHA256 token (``DALTON_CALLER_TOKEN``) using a subkey derived via HKDF
from ``DALTON_RESEARCH_ADMIN_TOKEN`` (falling back to ``DALTON_BRIDGE_ADMIN_TOKEN``,
neither of which enters the sandbox). The research host only trusts
workspace/user/run_origin from a verified, unexpired token.
"""

from __future__ import annotations

import base64
import contextlib
import contextvars
import hashlib
import hmac
import json
import logging
import math
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "abound_caller_from_config",
    "bound_caller",
    "bound_caller_from_config",
    "caller_env",
    "clamp_caller_tier",
    "is_system_caller_id",
    "normalize_caller_tier",
    "resolve_caller_tier",
    "resolve_caller_tier_from_config",
    "sign_caller_token",
    "sign_caller_token_for_user",
    "verify_caller_token",
    "verify_caller_token_live",
]

_CALLER_TOKEN_HKDF_INFO = b"dalton-bridge-caller-v1"
_DEFAULT_EXP_FALLBACK_S = 21600
_VALID_CALLER_TIERS: frozenset[str] = frozenset({"admin", "internal", "external"})
_CALLER_TIER_RANK: dict[str, int] = {"external": 0, "internal": 1, "admin": 2}
_TRUSTED_CALLER_TOKEN_SERVICE_IDS: frozenset[str] = frozenset(
    {
        "ops:check-bridge",
        "ops:preflight",
        "system:data-map-probe",
        "backend-discovery",
    }
)

_current: contextvars.ContextVar[Mapping[str, Any] | None] = contextvars.ContextVar(
    "dalton_caller_identity", default=None
)

_ENV_NAMES: tuple[tuple[str, str], ...] = (
    ("user", "DALTON_CALLER_USER"),
    ("workspace", "DALTON_CALLER_WORKSPACE"),
    ("thread", "DALTON_CALLER_THREAD"),
)


def _clean(value: Any) -> str:
    text = str(value or "").strip()
    # A value HTTP cannot frame, or that could smuggle another header, is
    # dropped rather than trimmed into something the caller never said.
    if any(ch in text for ch in "\r\n\t "):
        return ""
    return text


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode_strict(segment: str) -> bytes:
    if not segment or "=" in segment:
        raise ValueError("invalid base64url segment")
    padded = segment + "=" * ((4 - len(segment) % 4) % 4)
    decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
    if _b64url_encode(decoded) != segment:
        raise ValueError("non-canonical base64url segment")
    return decoded


def _derive_caller_hmac_key(admin_token: str | None = None) -> bytes | None:
    """Derive a dedicated HMAC-SHA256 subkey from admin token via HKDF."""
    if admin_token is None:
        from src.dalton.settings import (
            get_dalton_bridge_admin_token,
            get_dalton_research_admin_token,
        )

        secret = get_dalton_research_admin_token() or get_dalton_bridge_admin_token()
    else:
        secret = str(admin_token).strip()
    if not secret:
        return None
    # RFC 5869 HKDF-SHA256 with HashLen zero-byte salt and domain-separated info.
    prk = hmac.new(b"\x00" * 32, secret.encode("utf-8"), hashlib.sha256).digest()
    return hmac.new(prk, _CALLER_TOKEN_HKDF_INFO + b"\x01", hashlib.sha256).digest()


def _default_exp() -> int:
    try:
        from src.config.settings import get_workflow_timeout

        ttl = int(get_workflow_timeout())
    except Exception:
        ttl = _DEFAULT_EXP_FALLBACK_S
    if ttl <= 0:
        ttl = _DEFAULT_EXP_FALLBACK_S
    return int(math.ceil(time.time())) + ttl


def _coerce_exp(exp: Any) -> int:
    if isinstance(exp, (int, float)) and not isinstance(exp, bool) and math.isfinite(exp):
        return int(math.ceil(float(exp)))
    return _default_exp()


def normalize_caller_tier(value: Any) -> str:
    """Normalize a caller tier to ``admin`` | ``internal`` | ``external`` (fail-closed)."""
    cleaned = _clean(value).lower()
    if cleaned in _VALID_CALLER_TIERS:
        return cleaned
    if cleaned == "company":
        return "internal"
    return "external"


async def resolve_caller_tier(user_id: Any) -> str:
    """Resolve ``user_id``'s tier via ``get_user_tier``; fail closed to ``external``."""
    uid = _clean(user_id)
    if not uid:
        return "external"
    try:
        from src.dalton.access_tiers import get_user_tier

        raw_tier = await get_user_tier(uid)
    except Exception as exc:
        logger.warning(
            "resolve_caller_tier failed for user_id=%s (treated as external): %s",
            uid,
            type(exc).__name__,
        )
        return "external"
    return normalize_caller_tier(raw_tier)


async def resolve_caller_tier_from_config(config: Any) -> str:
    """Resolve caller tier live (via 5s fenced cache) whenever ``user_id`` is present (§3.3)."""
    cfg = dict((config or {}).get("configurable") or {})
    user_id = cfg.get("user_id")
    if isinstance(user_id, str) and user_id.strip():
        return await resolve_caller_tier(user_id)
    cached = cfg.get("caller_tier")
    if isinstance(cached, str) and cached.strip():
        return normalize_caller_tier(cached)
    return "external"


def sign_caller_token(
    claims: Mapping[str, Any],
    *,
    exp: int | float | None = None,
    admin_token: str | None = None,
) -> str | None:
    """Sign caller identity and execution claims with the derived HKDF subkey.

    Payload fields: ``user``, ``workspace``, ``thread``, ``run_origin``,
    ``run_id``, ``turn_origin_automation_id``, ``automation_execution_id``,
    ``tier``, and ``exp``.
    """
    hmac_key = _derive_caller_hmac_key(admin_token)
    if hmac_key is None:
        return None
    raw_origin = _clean(claims.get("run_origin"))
    payload = {
        "user": _clean(claims.get("user")),
        "workspace": _clean(claims.get("workspace")),
        "thread": _clean(claims.get("thread")),
        "run_origin": "automation" if raw_origin == "automation" else "",
        "run_id": _clean(claims.get("run_id")),
        "turn_origin_automation_id": _clean(claims.get("turn_origin_automation_id")),
        "automation_execution_id": _clean(claims.get("automation_execution_id")),
        "tier": normalize_caller_tier(claims.get("tier")),
        "exp": _coerce_exp(exp if exp is not None else claims.get("exp")),
    }
    payload_bytes = json.dumps(
        payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False
    ).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    sig = hmac.new(hmac_key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


async def sign_caller_token_for_user(
    user_id: Any,
    *,
    workspace_id: Any = "",
    thread_id: Any = "",
    run_origin: Any = "",
    run_id: Any = "",
    turn_origin_automation_id: Any = "",
    automation_execution_id: Any = "",
    exp: int | float | None = None,
    admin_token: str | None = None,
) -> str | None:
    """Resolve ``user_id``'s tier asynchronously and sign a per-request caller token.

    Intended entrypoint for host-side gateways (such as the MCP gateway) that hold
    a verified ``user_id`` and mint ``X-Dalton-Caller-Token`` on behalf of the caller.
    Fails closed to ``tier="external"`` when ``user_id`` is blank or tier lookup fails.
    """
    tier = await resolve_caller_tier(user_id)
    return sign_caller_token(
        {
            "user": user_id,
            "workspace": workspace_id,
            "thread": thread_id,
            "run_origin": run_origin,
            "run_id": run_id,
            "turn_origin_automation_id": turn_origin_automation_id,
            "automation_execution_id": automation_execution_id,
            "tier": tier,
        },
        exp=exp,
        admin_token=admin_token,
    )


def verify_caller_token(
    token: str,
    *,
    admin_token: str | None = None,
    now_ts: float | None = None,
) -> dict[str, str] | None:
    """Verify HMAC-SHA256 signature and ``exp`` on an opaque ``DALTON_CALLER_TOKEN``.

    Returns the full claim dictionary ``{user, workspace, thread, run_origin,
    run_id, turn_origin_automation_id, automation_execution_id}`` on success,
    or ``None`` on any format, signature, or expiry failure.
    """
    try:
        hmac_key = _derive_caller_hmac_key(admin_token)
        if hmac_key is None:
            return None
        raw = str(token or "").strip()
        parts = raw.split(".")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            return None
        payload_b64, sig_b64 = parts[0], parts[1]
        payload_ascii = payload_b64.encode("ascii")
        supplied_sig = _b64url_decode_strict(sig_b64)
        expected_sig = hmac.new(hmac_key, payload_ascii, hashlib.sha256).digest()
        if not hmac.compare_digest(supplied_sig, expected_sig):
            return None
        claims = json.loads(_b64url_decode_strict(payload_b64).decode("utf-8"))
        if not isinstance(claims, dict):
            return None
        exp = claims.get("exp")
        if (
            not isinstance(exp, (int, float))
            or isinstance(exp, bool)
            or not math.isfinite(exp)
        ):
            return None
        now = float(now_ts) if now_ts is not None else time.time()
        if now > float(exp):
            return None
        raw_origin = _clean(claims.get("run_origin")).lower()
        return {
            "user": _clean(claims.get("user")),
            "workspace": _clean(claims.get("workspace")),
            "thread": _clean(claims.get("thread")),
            "run_origin": "automation" if raw_origin == "automation" else "",
            "run_id": _clean(claims.get("run_id")),
            "turn_origin_automation_id": _clean(claims.get("turn_origin_automation_id")),
            "automation_execution_id": _clean(claims.get("automation_execution_id")),
            "tier": normalize_caller_tier(claims.get("tier")),
        }
    except Exception:
        return None


def is_system_caller_id(user_id: Any) -> bool:
    """Return True for trusted signed service/probe caller IDs without user role rows."""
    from src.dalton.company_identity import is_company_system_user

    uid = _clean(user_id).lower()
    if not uid:
        return False
    return is_company_system_user(uid) or uid in _TRUSTED_CALLER_TOKEN_SERVICE_IDS


def clamp_caller_tier(token_tier: Any, live_tier: Any) -> str:
    """Return the lower of ``token_tier`` and ``live_tier`` (never elevates a token)."""
    tok = normalize_caller_tier(token_tier)
    live = normalize_caller_tier(live_tier)
    return tok if _CALLER_TIER_RANK[tok] <= _CALLER_TIER_RANK[live] else live


async def verify_caller_token_live(
    token: str,
    *,
    admin_token: str | None = None,
    now_ts: float | None = None,
    pool: Any = None,
) -> dict[str, str] | None:
    """Verify HMAC + ``exp`` on ``token`` and clamp ``tier`` to the user's current live tier.

    Reuses ``src.dalton.access_tiers.get_user_tier(uid, conn=...)`` directly (no
    second identity cache). When the caller passes an open ``pool`` (such as
    ``ResearchHostRuntime._db_pool``), checks out a connection from that pool;
    otherwise calls ``get_user_tier(uid)`` directly. Fails closed to
    ``"external"`` on any lookup failure or missing role row.
    """
    claims = verify_caller_token(token, admin_token=admin_token, now_ts=now_ts)
    if claims is None:
        return None

    tok_tier = normalize_caller_tier(claims.get("tier"))
    claims["tier"] = tok_tier
    if tok_tier == "external":
        return claims

    uid = _clean(claims.get("user"))
    if not uid:
        claims["tier"] = "external"
        return claims
    if is_system_caller_id(uid):
        return claims

    try:
        from src.dalton.access_tiers import get_user_tier

        if pool is not None and not getattr(pool, "closed", True):
            async with pool.connection(timeout=1.5) as conn:
                live_tier = await get_user_tier(uid, conn=conn)
        else:
            live_tier = await get_user_tier(uid)
    except Exception as exc:
        logger.warning(
            "verify_caller_token_live tier lookup failed for user=%s (clamped to external): %s",
            uid,
            type(exc).__name__,
        )
        live_tier = "external"

    claims["tier"] = clamp_caller_tier(tok_tier, live_tier)
    return claims


@contextlib.contextmanager
def bound_caller(
    user_id: Any,
    workspace_id: Any,
    thread_id: Any,
    *,
    run_origin: Any = None,
    run_id: Any = None,
    turn_origin_automation_id: Any = None,
    automation_execution_id: Any = None,
    tier: Any = None,
    exp: int | float | None = None,
) -> Iterator[None]:
    """Bind the caller's identity for the awaited body, best effort.

    Never raises and never widens: an unset identity binds nothing, and the
    reset is unconditional so one call cannot leak into the next.
    """
    values: dict[str, Any] = {
        key: cleaned
        for key, raw in (
            ("user", user_id),
            ("workspace", workspace_id),
            ("thread", thread_id),
            ("run_origin", run_origin),
            ("run_id", run_id),
            ("turn_origin_automation_id", turn_origin_automation_id),
            ("automation_execution_id", automation_execution_id),
        )
        if (cleaned := _clean(raw))
    }
    if not values:
        yield
        return
    values["tier"] = normalize_caller_tier(tier)
    values["exp"] = _coerce_exp(exp)
    token = _current.set(values)
    try:
        yield
    finally:
        _current.reset(token)


def bound_caller_from_config(
    config: Any,
    fallback_thread_id: str,
    *,
    tier: Any = None,
) -> contextlib.AbstractContextManager[None]:
    """Bind caller identity from a LangGraph ``RunnableConfig`` synchronously."""
    cfg = dict((config or {}).get("configurable") or {})
    run_origin = "automation" if cfg.get("turn_origin_automation_id") else None
    run_id = cfg.get("run_id") or cfg.get("response_id")
    turn_origin_automation_id = cfg.get("turn_origin_automation_id")
    automation_execution_id = cfg.get("automation_execution_id")
    effective_tier = tier if tier is not None else cfg.get("caller_tier")
    raw_deadline = cfg.get("turn_deadline")
    raw_limit = cfg.get("turn_time_limit")
    exp: int | None = None
    if (
        isinstance(raw_deadline, (int, float))
        and not isinstance(raw_deadline, bool)
        and math.isfinite(raw_deadline)
    ):
        exp = int(math.ceil(float(raw_deadline)))
    elif (
        isinstance(raw_limit, (int, float))
        and not isinstance(raw_limit, bool)
        and math.isfinite(raw_limit)
        and float(raw_limit) > 0
    ):
        exp = int(math.ceil(time.time() + float(raw_limit)))
    return bound_caller(
        cfg.get("user_id"),
        cfg.get("workspace_id"),
        cfg.get("thread_id") or fallback_thread_id,
        run_origin=run_origin,
        run_id=run_id,
        turn_origin_automation_id=turn_origin_automation_id,
        automation_execution_id=automation_execution_id,
        tier=effective_tier,
        exp=exp,
    )


@contextlib.asynccontextmanager
async def abound_caller_from_config(
    config: Any,
    fallback_thread_id: str,
) -> AsyncIterator[None]:
    """Resolve caller tier asynchronously and bind caller identity for the awaited body."""
    caller_tier = await resolve_caller_tier_from_config(config)
    with bound_caller_from_config(config, fallback_thread_id, tier=caller_tier):
        yield


def caller_env() -> dict[str, str]:
    """The bound identity as the job env's ``DALTON_CALLER_*`` variables."""
    current = _current.get() or {}
    env: dict[str, str] = {
        env_name: str(current[key])
        for key, env_name in _ENV_NAMES
        if current.get(key)
    }
    if current:
        signed = sign_caller_token(current)
        if signed:
            env["DALTON_CALLER_TOKEN"] = signed
    return env
