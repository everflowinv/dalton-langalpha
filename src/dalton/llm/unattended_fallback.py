"""Unattended-turn subscription quota fallback and pre-dispatch model selection.

Scoped to ``$0`` admin-whitelisted OAuth subscription pool fallback:
- Trusted server-side unattended source classification (never trusting client-supplied fields).
- Structured OAuth subscription availability & Redis quota cooldown probing (using the exact
  same structured terminal quota/auth rules as ``is_quota_or_auth_switch_trigger``; plain 429
  rate limits and transient ``OAuthRefreshUnavailable`` never trigger switching).
- Unified admin-whitelisted ``$0`` subscription pool (``internal_llm.allowed_models``) shared
  across pre-dispatch automation/wakeup selection, ``/internal/llm/complete``, and ``assist_json``.
- Live pre-dispatch admission re-verification: role policy (L21), whitelist & system-catalog
  isolation, latest org policy via ``policy_refuses`` + ``OWN_SUBSCRIPTIONS``, strict
  subject/payer unity, ``$0`` OAuth-only enforcement, and live subscription availability.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import HTTPException

from src.dalton.services.team_model_catalog.snapshot import (
    RouteFingerprint,
    resolve_live_route_fingerprint,
)
from src.llms.error_classification import sdk_status_code
from src.llms.provider_errors import read_refusal
from src.server.contracts.turn_kinds import (
    UNWATCHED_RUN_META,
    classify_origin,
    posted_by_server,
    run_unwatched,
)

logger = logging.getLogger(__name__)

_HKT = timezone(timedelta(hours=8))

# Structured refusal reasons representing terminal subscription quota exhaustion or
# confirmed invalid credentials (plain 429 / ``rate_limited`` is explicitly excluded).
QUOTA_OR_AUTH_REASONS: frozenset[str] = frozenset(
    {
        "plan_limit",
        "quota_exceeded",
        "out_of_credit",
        "plan_excludes",
        "invalid_key",
    }
)

# Confirmed terminal OAuth HTTP refusal types (transient ``oauth_refresh_unavailable`` is excluded
# so temporary refresh network/lock failures remain retryable).
TERMINAL_AUTH_HTTP_TYPES: frozenset[str] = frozenset(
    {
        "oauth_reauth_required",
        "oauth_plan_no_api_access",
        "oauth_required",
    }
)


@dataclass(frozen=True)
class SubscriptionAvailability:
    """Structured availability status for a subscription model."""

    available: bool
    kind: (
        Literal[
            "auth_unavailable",
            "capacity_unavailable",
            "quota_cooldown",
            "rate_limit_cooldown",
        ]
        | None
    ) = None
    refusal_code: str | None = None
    provider: str | None = None
    reset_at: datetime | None = None
    cooldown_key: str | None = None
    message: str | None = None
    model_name: str = ""


@dataclass(frozen=True)
class FallbackAdmissionResult:
    """Outcome of live admission checks before selecting a ``$0`` subscription fallback model."""

    admitted: bool
    model_name: str
    reason: str | None = None
    billing: str = "oauth"
    route: RouteFingerprint | None = None
    capacity_cooled: bool = False


# ---------------------------------------------------------------------------
# 1. Trusted server-side unattended & channel-chat source classification
# ---------------------------------------------------------------------------

# Human chat channels eligible for single-turn ``$0`` subscription pool fallback
# (Feishu / WeChat / Discord). Web UI and other surfaces remain manual-pick only.
CHANNEL_CHAT_PLATFORMS: frozenset[str] = frozenset({"feishu", "weixin", "discord"})


def extract_channel_chat_platform(
    request: Any = None,
    *,
    run_metadata: Mapping[str, Any] | None = None,
    platform: str | None = None,
) -> str | None:
    """Return normalized channel platform (``feishu`` / ``weixin`` / ``discord``) or ``None``."""
    raw = platform
    if raw is None and request is not None:
        raw = getattr(request, "platform", None)
    if raw is None and isinstance(run_metadata, Mapping):
        raw = run_metadata.get("platform")
    if not isinstance(raw, str) or not raw.strip():
        return None
    from ptc_agent.agent.middleware.runtime_context.surface import parse_surface

    name = parse_surface(raw).name
    if isinstance(name, str):
        norm = name.strip().lower()
        if norm in CHANNEL_CHAT_PLATFORMS:
            return norm
    return None


def is_channel_chat_turn(
    request: Any = None,
    *,
    run_metadata: Mapping[str, Any] | None = None,
    run_row: Mapping[str, Any] | None = None,
    query_type: str | None = None,
    platform: str | None = None,
    service_token_verified: bool | None = None,
) -> bool:
    """Return True strictly for service-token-verified Feishu/WeChat/Discord human chat turns.

    Trusted source provenance:
    - ``service_token_verified`` MUST be explicitly ``True`` (derived strictly from
      ``src.dalton.auth.dispatch.is_verified_service_token_request`` — an actual
      ``X-Service-Token`` match against a configured ``INTERNAL_SERVICE_TOKEN``).
      Browser/web clients forging ``platform="feishu"`` and unkeyed OSS local requests
      declaring ``X-Dispatch: background`` + ``platform="feishu"`` always have
      ``service_token_verified=False`` and are rejected.
    - ``platform`` must normalize to ``feishu``, ``weixin``, or ``discord``.
    - Unattended / server-notification / automation turns return ``False`` here (they
      are handled by ``is_unattended_turn`` under ``DALTON_UNATTENDED_QUOTA_FALLBACK_ENABLED``).
    """
    if service_token_verified is not True:
        return False

    chan_platform = extract_channel_chat_platform(
        request,
        run_metadata=run_metadata,
        platform=platform,
    )
    if chan_platform is None:
        return False

    if is_unattended_turn(
        request,
        run_metadata=run_metadata,
        run_row=run_row,
        query_type=query_type,
        platform=chan_platform,
        from_service=True,
    ):
        return False

    return True


def resolve_eligible_channel_quota_fallback_platform(
    request: Any = None,
    *,
    run_metadata: Mapping[str, Any] | None = None,
    run_row: Mapping[str, Any] | None = None,
    query_type: str | None = None,
    platform: str | None = None,
    service_token_verified: bool | None = None,
    retry_of_run_id: str | None = None,
    unattended_eligible: bool = False,
) -> str | None:
    """Single canonical predicate for channel-chat single-turn quota fallback eligibility.

    Shared by ``messaging.py`` (flagged-subscription gate),
    ``automation_thread_model.resolve_turn_config_with_automation_inheritance``, and
    ``automation_subscription_fallback.resolve_ptc_turn_llm_config``.

    Returns normalized platform (``"feishu"`` / ``"weixin"`` / ``"discord"``) when the
    turn is eligible and the channel fallback switch + capabilities are enabled;
    otherwise returns ``None``.
    """
    if unattended_eligible:
        return None
    eff_retry = (
        retry_of_run_id
        if retry_of_run_id is not None
        else getattr(request, "retry_of_run_id", None)
    )
    if eff_retry or getattr(request, "hitl_response", None):
        return None
    if not is_channel_chat_turn(
        request,
        run_metadata=run_metadata,
        run_row=run_row,
        query_type=query_type,
        platform=platform,
        service_token_verified=service_token_verified,
    ):
        return None
    chan_platform = extract_channel_chat_platform(
        request,
        run_metadata=run_metadata,
        platform=platform,
    )
    if chan_platform is None:
        return None
    from src.dalton.settings import is_channel_quota_fallback_enabled

    return chan_platform if is_channel_quota_fallback_enabled(platform=chan_platform) else None


def resolve_quota_fallback_scope(
    request: Any = None,
    *,
    run_metadata: Mapping[str, Any] | None = None,
    run_row: Mapping[str, Any] | None = None,
    query_type: str | None = None,
    platform: str | None = None,
    from_service: bool | None = None,
    service_token_verified: bool | None = None,
    internal_endpoint: bool = False,
    assist_call: bool = False,
) -> Literal["unattended", "channel_chat"] | None:
    """Return which quota-fallback scope applies to this turn, or ``None``.

    - ``"unattended"`` when ``is_unattended_turn`` and ``is_unattended_quota_fallback_enabled()``.
    - ``"channel_chat"`` when ``resolve_eligible_channel_quota_fallback_platform`` returns
      a channel platform (strictly gated on ``service_token_verified is True``).
    - ``None`` for web human turns, spoofed clients, unkeyed OSS local requests, or disabled switches.
    """
    from src.dalton.settings import is_unattended_quota_fallback_enabled

    if is_unattended_turn(
        request,
        run_metadata=run_metadata,
        run_row=run_row,
        query_type=query_type,
        platform=platform,
        from_service=from_service,
        internal_endpoint=internal_endpoint,
        assist_call=assist_call,
    ):
        return "unattended" if is_unattended_quota_fallback_enabled() else None

    if (
        resolve_eligible_channel_quota_fallback_platform(
            request,
            run_metadata=run_metadata,
            run_row=run_row,
            query_type=query_type,
            platform=platform,
            service_token_verified=service_token_verified,
        )
        is not None
    ):
        return "channel_chat"

    return None


def is_unattended_turn(
    request: Any = None,
    *,
    run_metadata: Mapping[str, Any] | None = None,
    run_row: Mapping[str, Any] | None = None,
    query_type: str | None = None,
    platform: str | None = None,
    from_service: bool | None = None,
    internal_endpoint: bool = False,
    assist_call: bool = False,
) -> bool:
    """Return True strictly for server-trusted unattended turns.

    Only server-stamped fields are consulted (``query_type`` is stripped from
    non-service requests at ingress in ``messaging.py``).
    """
    if internal_endpoint or assist_call:
        return True

    meta: dict[str, Any] = {}
    if isinstance(run_row, Mapping) and isinstance(run_row.get("metadata"), Mapping):
        meta.update(run_row["metadata"])
    if isinstance(run_metadata, Mapping):
        meta.update(run_metadata)

    qt = query_type if query_type is not None else getattr(request, "query_type", None)
    plat = platform if platform is not None else getattr(request, "platform", None)

    if meta.get("automation_execution_id") or meta.get("automation_id"):
        return True
    if classify_origin(meta, qt if from_service is not False else None) == "automation":
        return True

    if run_row is not None and run_unwatched(run_row) is True:
        return True
    if meta.get(UNWATCHED_RUN_META) is True:
        return True

    if meta.get("report_back_ptc_thread_id") or meta.get("cos_handoff"):
        return True

    if from_service is False:
        return False

    if posted_by_server(qt, plat):
        return True

    origin = getattr(request, "origin", None)
    origin_type = getattr(origin, "type", None)
    if origin_type == "automation":
        return True
    if (
        origin_type == "agent"
        and not plat
        and getattr(request, "steer_job_id", None)
    ):
        return True

    return False


# ---------------------------------------------------------------------------
# 2. Structured cooldown & subscription availability probing
# ---------------------------------------------------------------------------


def _parse_iso_or_epoch(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def resolve_oauth_credential_id_from_row(conn_row: Mapping[str, Any] | None) -> str:
    """Compute the exact non-secret credential identity used by ``model_resilience.quota_redis_key``."""
    if not isinstance(conn_row, Mapping):
        return ""
    from src.dalton.llm.oauth_refresh import credential_identity

    account_id = str(conn_row.get("account_id") or "").strip()
    cred_id = credential_identity(
        account_id=account_id,
        email=conn_row.get("email"),
        updated_at=conn_row.get("updated_at"),
    )
    if not cred_id and account_id and not account_id.startswith("muse-api-key"):
        cred_id = account_id
    return cred_id


def build_quota_cooldown_key(
    *,
    user_id: str,
    model_name: str,
    provider: str,
    is_custom: bool = False,
    credential_id: str = "",
    account_id: str = "",
) -> str | None:
    """Build the Redis cooldown coordination key matching ``model_resilience.quota_redis_key``."""
    if not user_id or not provider or not model_name:
        return None
    from src.dalton.credentials import credential_user_id
    from src.dalton.llm.antigravity_series import quota_cooldown_target
    from src.ptc_agent.agent.middleware.model_resilience import _QUOTA_EXHAUSTED_REDIS_PREFIX

    if str(user_id) == "platform":
        cred_user = "platform"
    else:
        try:
            cred_user = credential_user_id(str(user_id))
        except Exception:
            cred_user = str(user_id)
    if not cred_user:
        return None
    eff_cred_id = (credential_id or "").strip()
    if not eff_cred_id:
        acct = (account_id or "").strip()
        if acct and not acct.startswith("muse-api-key"):
            eff_cred_id = acct
    scope_kind, target = quota_cooldown_target(provider, model_name, is_custom=is_custom)
    base = f"{_QUOTA_EXHAUSTED_REDIS_PREFIX}:{cred_user}:{provider}:{scope_kind}:{target}"
    return f"{base}:{eff_cred_id}" if eff_cred_id else base


def _compute_cooldown_redis_key_without_client(
    *,
    user_id: str,
    model_name: str,
    provider: str,
    model_id: str = "",
    is_custom: bool = False,
    credential_id: str = "",
    account_id: str = "",
) -> str | None:
    eff_name = (model_name or model_id or "").strip()
    return build_quota_cooldown_key(
        user_id=user_id,
        model_name=eff_name,
        provider=provider,
        is_custom=is_custom,
        credential_id=credential_id,
        account_id=account_id,
    )


def _resolve_model_subscription_info(
    model_name: str,
    *,
    prefs: Mapping[str, Any] | None = None,
    ignore_custom_models: bool = False,
) -> tuple[str | None, str, str, bool]:
    """Return ``(subscription_provider_id, catalog_provider, model_id, is_custom)``."""
    try:
        from src.llms.llm import LLM as LLMFactory
        from src.server.services.llm import user_models
        from src.server.services.llm.clients import subscription_route

        mc = LLMFactory.get_model_config()
        custom_entry = None
        if not ignore_custom_models and isinstance(prefs, Mapping):
            custom_entry = user_models.custom_model(dict(prefs), model_name)
        route = subscription_route(model_name, mc, custom_entry=custom_entry)
        entry = custom_entry if isinstance(custom_entry, Mapping) else mc.get_model_config(model_name)
        prov = str((entry or {}).get("provider") or "").strip() if isinstance(entry, Mapping) else ""
        mid = str((entry or {}).get("model_id") or model_name).strip() if isinstance(entry, Mapping) else model_name
        sub_id = route.subscription.id if route is not None else None
        return sub_id, prov or (sub_id or ""), mid, custom_entry is not None
    except Exception:
        return None, "", model_name, False


async def inspect_subscription_availability(
    user_id: str,
    model_name: str,
    *,
    client: Any = None,
    prefs: Mapping[str, Any] | None = None,
    ignore_custom_models: bool = False,
    include_any_cooldown: bool = False,
    include_capacity_cooldown: bool = False,
    now: datetime | None = None,
) -> SubscriptionAvailability:
    """Probe OAuth authorization health and Redis cooldown state for ``(user_id, model_name)``.

    Non-subscription models always return ``available=True``.
    When ``include_any_cooldown=False`` (default, used for primary switch-trigger checks),
    plain 429 / ``rate_limited`` / unstructured Redis entries return ``available=True``
    (matching ``is_quota_or_auth_switch_trigger``). When ``include_any_cooldown=True``
    (used when evaluating fallback candidates), any active quota/rate-limit cooldown record
    marks the candidate unavailable so cooled-down models are skipped.
    When ``include_capacity_cooldown=True`` (unattended callers only) and the provider is
    ``antigravity-oauth``, also reads ``dalton:capacity_unavailable:*`` after hard auth and
    quota checks.
    """
    now_dt = now or datetime.now(timezone.utc)
    now_ts = now_dt.timestamp()
    mk = str(model_name or "").strip()
    if not mk:
        return SubscriptionAvailability(available=True, model_name="")

    sub_provider, catalog_provider, model_id, is_custom = _resolve_model_subscription_info(
        mk, prefs=prefs, ignore_custom_models=ignore_custom_models
    )
    if not sub_provider:
        return SubscriptionAvailability(
            available=True,
            provider=catalog_provider or None,
            model_name=mk,
        )
    provider = sub_provider

    # 1. Check OAuth subscription auth status via oauth_tokens / oauth_health.
    resolved_credential_id = ""
    resolved_account_id = ""
    if user_id:
        try:
            from src.server.database.oauth_tokens import get_oauth_connection
            from src.server.services.oauth_health import connection_state

            conn_row = await get_oauth_connection(str(user_id), sub_provider)
            state = connection_state(conn_row)
            if state == "needs_reauth" and isinstance(conn_row, Mapping):
                code = str(conn_row.get("last_error_code") or "oauth_reauth_required")
                return SubscriptionAvailability(
                    available=False,
                    kind="auth_unavailable",
                    refusal_code=code,
                    provider=provider,
                    reset_at=None,
                    cooldown_key=None,
                    message=format_unattended_quota_notice(
                        "oauth_auth_unavailable", model_name=mk
                    ),
                    model_name=mk,
                )
            if state == "disconnected":
                return SubscriptionAvailability(
                    available=False,
                    kind="auth_unavailable",
                    refusal_code="oauth_required",
                    provider=provider,
                    reset_at=None,
                    cooldown_key=None,
                    message=format_unattended_quota_notice(
                        "oauth_auth_unavailable", model_name=mk
                    ),
                    model_name=mk,
                )
            if isinstance(conn_row, Mapping):
                resolved_credential_id = resolve_oauth_credential_id_from_row(conn_row)
                resolved_account_id = str(conn_row.get("account_id") or "").strip()
        except Exception:
            logger.debug(
                "[UNATTENDED_FALLBACK] OAuth health probe skipped for model=%s",
                mk,
                exc_info=True,
            )

    # 2. Compute Redis cooldown key matching model_resilience.quota_redis_key.
    cooldown_key: str | None = None
    if client is not None:
        try:
            from src.ptc_agent.agent.middleware.model_resilience import quota_redis_key

            cooldown_key = quota_redis_key(mk, client, user_id=user_id)
        except Exception:
            cooldown_key = None
    if cooldown_key is None and provider and user_id:
        cooldown_key = _compute_cooldown_redis_key_without_client(
            user_id=user_id,
            model_name=mk,
            provider=provider,
            model_id=model_id,
            is_custom=is_custom,
            credential_id=resolved_credential_id,
            account_id=resolved_account_id,
        )

    # 3. Read structured quota/rate-limit cooldown record from Redis.
    if cooldown_key:
        data: Any = None
        try:
            from src.utils.cache.redis_cache import get_cache_client

            data = await get_cache_client().get(cooldown_key)
        except Exception:
            logger.debug(
                "[UNATTENDED_FALLBACK] Redis cooldown probe unavailable for key=%s; failing open",
                cooldown_key,
            )
            data = None

        if isinstance(data, Mapping):
            expires_at_raw = data.get("expires_at")
            is_expired = isinstance(expires_at_raw, (int, float)) and float(expires_at_raw) <= now_ts
            if not is_expired:
                refusal_raw = data.get("refusal")
                refusal_code: str | None = None
                if isinstance(refusal_raw, Mapping):
                    raw_reason = refusal_raw.get("reason")
                    if isinstance(raw_reason, str) and raw_reason.strip():
                        refusal_code = raw_reason.strip()
                # Only surface provider-reported recovery times in notices; never expose
                # internal cooldown deadlines (`expires_at`) as a provider ETA.
                # Records written before `provider_reset_at` existed carry only `refusal.until`, which a
                # merge with a longer internal cooldown may have overwritten, so they show no ETA at all.
                reset_at: datetime | None = None
                if "provider_reset_at" in data:
                    reset_at = _parse_iso_or_epoch(data.get("provider_reset_at"))

                # Primary switch-trigger checks strictly require a structured terminal quota/auth refusal
                # reason (same judgment as is_quota_or_auth_switch_trigger): plain 429 / rate_limited /
                # unstructured records do not trigger switching. Candidate checks (include_any_cooldown=True)
                # treat any active cooldown record as unavailable so cooled-down candidates are skipped.
                if refusal_code not in QUOTA_OR_AUTH_REASONS:
                    if include_any_cooldown:
                        return SubscriptionAvailability(
                            available=False,
                            kind="rate_limit_cooldown",
                            refusal_code=refusal_code or "rate_limited",
                            provider=provider,
                            reset_at=reset_at,
                            cooldown_key=cooldown_key,
                            model_name=mk,
                        )
                else:
                    return SubscriptionAvailability(
                        available=False,
                        kind="quota_cooldown",
                        refusal_code=refusal_code,
                        provider=provider,
                        reset_at=reset_at,
                        cooldown_key=cooldown_key,
                        message=format_unattended_quota_notice(
                            "subscription_quota_exhausted",
                            model_name=mk,
                            reset_at=reset_at,
                            now=now_dt,
                        ),
                        model_name=mk,
                    )

    # 4. Short-term capacity cooldown (dalton:capacity_unavailable:*): unattended & Antigravity only.
    if include_capacity_cooldown:
        from src.dalton.llm.antigravity_series import ANTIGRAVITY_PROVIDER

        if provider == ANTIGRAVITY_PROVIDER:
            cap_user_id = str(user_id or "").strip()
            cap_cred_id = resolved_credential_id
            if client is not None and (not cap_user_id or not cap_cred_id):
                try:
                    from src.dalton.llm.oauth_refresh import oauth_rebuild_spec

                    spec = oauth_rebuild_spec(client)
                    if spec is not None:
                        if not cap_user_id and spec.user_id:
                            cap_user_id = str(spec.user_id).strip()
                        if not cap_cred_id:
                            cap_cred_id = (spec.credential_id or "").strip()
                            if not cap_cred_id:
                                acct = (spec.account_id or "").strip()
                                if acct and not acct.startswith("muse-api-key"):
                                    cap_cred_id = acct
                except Exception:
                    pass
            if cap_user_id:
                try:
                    from src.dalton.llm.credential_health import read_capacity_unavailable_cooldown
                    from src.utils.cache.redis_cache import get_cache_client

                    cap_key, cap_data = await read_capacity_unavailable_cooldown(
                        user_id=cap_user_id,
                        provider=provider,
                        model_name=mk,
                        credential_id=cap_cred_id,
                        now_ts=now_ts,
                        cache=get_cache_client(),
                    )
                    if cap_data is not None:
                        cap_reason = str(cap_data.get("reason") or "capacity_exhausted_503").strip()
                        return SubscriptionAvailability(
                            available=False,
                            kind="capacity_unavailable",
                            refusal_code=cap_reason or "capacity_exhausted_503",
                            provider=provider,
                            reset_at=None,
                            cooldown_key=cap_key,
                            message=format_unattended_quota_notice(
                                "subscription_capacity_unavailable", model_name=mk
                            ),
                            model_name=mk,
                        )
                except Exception:
                    logger.debug(
                        "[UNATTENDED_FALLBACK] Capacity cooldown probe unavailable for model=%s; failing open",
                        mk,
                    )

    return SubscriptionAvailability(
        available=True,
        provider=provider,
        cooldown_key=cooldown_key,
        model_name=mk,
    )


# ---------------------------------------------------------------------------
# 3. Single admin-whitelisted $0 subscription pool resolution
# ---------------------------------------------------------------------------


def _classify_candidate_billing(
    model_name: str,
    *,
    prefs: Mapping[str, Any] | None = None,
    ignore_custom_models: bool = True,
) -> tuple[str, str]:
    """Return ``(billing_kind, provider)`` where ``billing_kind`` is ``'oauth'``, ``'cash'``, or ``'platform'``."""
    try:
        from src.dalton.llm.complete import resolve_model_billing_and_provider

        billing, prov = resolve_model_billing_and_provider(model_name)
        b_norm = str(billing or "cash").strip().lower()
        if b_norm in ("oauth", "subscription"):
            return "oauth", prov
        if b_norm == "platform":
            return "platform", prov
        return "cash", prov
    except Exception:
        sub_id, prov, _, _ = _resolve_model_subscription_info(
            model_name, prefs=prefs, ignore_custom_models=ignore_custom_models
        )
        if sub_id:
            return "oauth", sub_id
        return "cash", prov


def get_admin_subscription_whitelist() -> list[str]:
    """Return the ordered admin-whitelisted ``$0`` subscription pool (``internal_llm.allowed_models``)."""
    from src.dalton.settings import get_dalton_config

    raw = get_dalton_config().internal_llm.allowed_models
    seen: set[str] = set()
    ordered: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        m = item.strip()
        if m and m not in seen:
            seen.add(m)
            ordered.append(m)
    return ordered


def is_verified_system_subscription_model(model_key: str) -> bool:
    """Return True only when ``model_key`` is a built-in system-catalog ``$0`` OAuth subscription model."""
    mk = str(model_key or "").strip()
    if not mk:
        return False
    try:
        from src.llms.llm import LLM as LLMFactory

        if LLMFactory.get_model_config().get_model_config(mk) is None:
            return False
    except Exception:
        return False
    billing, _ = _classify_candidate_billing(mk, ignore_custom_models=True)
    return billing == "oauth"


def resolve_unattended_fallback_chain(
    *,
    primary_model: str | None = None,
    allowed_pool: Sequence[str] | None = None,
    skip_cooldown_keys: Iterable[str] | None = None,
    user_id: str | None = None,
    ignore_custom_models: bool = True,
) -> list[str]:
    """Resolve ordered ``$0`` OAuth subscription fallback candidates strictly from the admin whitelist.

    Preserves the admin whitelist order, filtering out ``primary_model``, non-system / non-OAuth
    models, and candidates sharing a cooled-down scope in ``skip_cooldown_keys``.
    """
    _ = ignore_custom_models  # Always system-catalog-only ($0 subscription whitelist).
    raw_pool = list(allowed_pool) if allowed_pool is not None else get_admin_subscription_whitelist()
    skip_keys = {str(k).strip() for k in (skip_cooldown_keys or ()) if str(k).strip()}
    primary_norm = str(primary_model or "").strip()

    seen_models: set[str] = set()
    result: list[str] = []

    for raw in raw_pool:
        cand = str(raw or "").strip()
        if not cand or cand == primary_norm or cand in seen_models:
            continue
        if not is_verified_system_subscription_model(cand):
            continue

        if user_id and skip_keys:
            sub_id, prov, mid, is_custom = _resolve_model_subscription_info(
                cand, ignore_custom_models=True
            )
            ckey = _compute_cooldown_redis_key_without_client(
                user_id=user_id,
                model_name=cand,
                provider=sub_id or prov,
                model_id=mid,
                is_custom=is_custom,
            )
            if ckey and any(sk == ckey or sk.startswith(f"{ckey}:") for sk in skip_keys):
                continue

        seen_models.add(cand)
        result.append(cand)

    return result


# ---------------------------------------------------------------------------
# 4. Structured switch-trigger classification
# ---------------------------------------------------------------------------


def _is_real_http_5xx(exc: BaseException | None) -> bool:
    """Return True when ``exc`` carries a real SDK/HTTP 5xx status code (never parsed from prose)."""
    if exc is None:
        return False
    status = sdk_status_code(exc)
    return isinstance(status, int) and 500 <= status < 600


def is_terminal_auth_http_error(exc: BaseException | None) -> bool:
    """Return True only for confirmed terminal OAuth HTTP refusals (never ``oauth_refresh_unavailable``)."""
    return (
        isinstance(exc, HTTPException)
        and isinstance(exc.detail, Mapping)
        and exc.detail.get("type") in TERMINAL_AUTH_HTTP_TYPES
    )


def is_quota_or_auth_switch_trigger(exc: BaseException | None) -> bool:
    """Return True ONLY for confirmed terminal quota refusals or terminal OAuth auth failures.

    Transient network errors, timeouts, generic 429 rate limits, 5xx errors, and transient
    ``OAuthRefreshUnavailable`` / ``oauth_refresh_unavailable`` return ``False``.
    """
    if exc is None:
        return False

    # Real HTTP 5xx is always a transient upstream error, even if headers/body mention quota.
    if _is_real_http_5xx(exc):
        return False

    from src.dalton.llm.oauth_refresh import get_transient_oauth_refresh_error
    from src.ptc_agent.agent.middleware.model_resilience import _RemoteQuotaExhaustedError
    from src.server.services.oauth_health import OAuthReauthRequired, OAuthRefreshUnavailable
    from src.server.services.oauth_protocol import OAuthPlanNoApiAccess

    # Transient OAuth token refresh errors must remain retryable, never terminal auth failure.
    if isinstance(exc, OAuthRefreshUnavailable):
        return False
    if isinstance(exc, HTTPException) and isinstance(exc.detail, Mapping):
        dtype = exc.detail.get("type")
        if dtype == "oauth_refresh_unavailable":
            return False
        if dtype in TERMINAL_AUTH_HTTP_TYPES:
            return True
    if get_transient_oauth_refresh_error(exc) is not None:
        return False

    if isinstance(exc, _RemoteQuotaExhaustedError):
        refusal = read_refusal(exc)
        return refusal is not None and refusal.reason in QUOTA_OR_AUTH_REASONS

    if isinstance(exc, (OAuthReauthRequired, OAuthPlanNoApiAccess)):
        return True

    refusal = read_refusal(exc)
    if refusal is not None and refusal.reason in QUOTA_OR_AUTH_REASONS:
        return True

    # Explicit 401/402 HTTP status after auth failed
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and status in (401, 402):
        return True

    cause = getattr(exc, "__cause__", None)
    if isinstance(cause, BaseException) and cause is not exc:
        if is_quota_or_auth_switch_trigger(cause):
            return True
    return False


def is_complete_result_quota_or_auth_trigger(result: Any) -> bool:
    """Return True ONLY when a ``DaltonCompleteResult`` carries structured terminal quota/auth metadata."""
    if result is None or getattr(result, "ok", False):
        return False
    if getattr(result, "quota_or_auth_trigger", False) is True:
        return True
    refusal_reason = getattr(result, "refusal_reason", None)
    if isinstance(refusal_reason, str) and refusal_reason.strip() in QUOTA_OR_AUTH_REASONS:
        return True
    if getattr(result, "error_kind", None) == "auth_expired":
        return True
    return False


# ---------------------------------------------------------------------------
# 5. Pre-dispatch live admission re-verification
# ---------------------------------------------------------------------------


def _policy_allows_model(
    policy: Any,
    model_name: str,
    billing: str,
    *,
    model_pref: Mapping[str, Any] | None = None,
    ignore_custom_models: bool = True,
) -> tuple[bool, str | None]:
    """Re-verify ``model_name`` against ``policy`` using canonical ``availability.policy_refuses``."""
    if policy is None:
        return True, None
    from src.server.services.llm.availability import policy_refuses
    from src.server.services.policy import OWN_SUBSCRIPTIONS, Policy

    if isinstance(policy, Policy):
        pref_dict = dict(model_pref) if isinstance(model_pref, Mapping) else {}
        if ignore_custom_models:
            pref_dict = {
                k: v
                for k, v in pref_dict.items()
                if k not in ("custom_models", "custom_providers")
            }
        refused_rule = policy_refuses(policy, pref_dict, model_name)
        if refused_rule is not None:
            return False, f"policy_denied:{refused_rule}"
        if billing == "oauth" and not policy.allows(OWN_SUBSCRIPTIONS):
            return False, f"policy_denied:{OWN_SUBSCRIPTIONS}"
        return True, None

    allows_model_fn = getattr(policy, "allows_model", None)
    if callable(allows_model_fn) and not allows_model_fn(model_name):
        return False, "policy_denied:models.allowed"
    if billing == "oauth":
        allows_fn = getattr(policy, "allows", None)
        if callable(allows_fn) and not allows_fn(OWN_SUBSCRIPTIONS):
            return False, f"policy_denied:{OWN_SUBSCRIPTIONS}"
    return True, None


def route_fingerprint_to_dict(route: RouteFingerprint) -> dict[str, Any]:
    """Serialize a 6-tuple :class:`RouteFingerprint` for run metadata / snapshot recording."""
    return {
        "model_key": route.model_key,
        "provider": route.provider,
        "model_id": route.model_id,
        "bound_base_url": route.bound_base_url,
        "key_fingerprint": route.key_fingerprint,
        "billing": route.billing,
    }


async def acquire_fallback_candidate_live(
    *,
    subject_user_id: str,
    candidate_model: str,
    payer_user_id: str | None = None,
    allowed_pool: Sequence[str] | None = None,
    ignore_custom_models: bool = True,
    policy: Any = None,
    model_pref: Mapping[str, Any] | None = None,
    conn: Any = None,
    require_policy_fn: Any = None,
    availability_fn: Any = None,
    resolve_route_fn: Any = None,
    include_capacity_cooldown: bool = False,
) -> FallbackAdmissionResult:
    """Re-verify a ``$0`` admin-whitelisted subscription candidate before pre-dispatch selection.

    Gates:
    1. Role policy forbidden variants (L21), admin whitelist membership, and system-catalog ``$0``
       OAuth subscription verification.
    2. Fresh org policy via canonical ``policy_refuses`` + ``OWN_SUBSCRIPTIONS``.
    3. Strict subject/payer identity unity and ``$0`` OAuth-only enforcement.
    4. Live subscription availability (OAuth auth health + structured Redis cooldown) and live
       ``RouteFingerprint`` resolution for run snapshot recording.
    """
    _ = ignore_custom_models  # Always enforce system-catalog-only ($0 subscription whitelist).
    mk = str(candidate_model or "").strip()
    subj = str(subject_user_id or "").strip()
    if not mk or not subj:
        return FallbackAdmissionResult(
            admitted=False, model_name=mk, reason="invalid_candidate_or_subject"
        )

    eff_payer = str(payer_user_id or subj).strip()

    # Gate 1a: Role policy forbidden variants (L21)
    try:
        from src.dalton.llm.role_policy import is_forbidden_for_roles

        if is_forbidden_for_roles(mk):
            return FallbackAdmissionResult(
                admitted=False, model_name=mk, reason="forbidden_for_roles"
            )
    except Exception:
        pass

    # Gate 1b: Admin whitelist membership & verified system subscription model
    pool = list(allowed_pool) if allowed_pool is not None else get_admin_subscription_whitelist()
    if mk not in pool:
        return FallbackAdmissionResult(
            admitted=False, model_name=mk, reason="not_in_subscription_whitelist"
        )
    if not is_verified_system_subscription_model(mk):
        return FallbackAdmissionResult(
            admitted=False, model_name=mk, reason="non_subscription_fallback_disabled"
        )

    # Gate 2: Fresh org policy via canonical policy_refuses
    effective_policy = policy
    if effective_policy is None:
        try:
            if require_policy_fn is not None:
                effective_policy = await require_policy_fn(subj)
            else:
                from src.server.services.account import require_policy

                effective_policy = await require_policy(subj)
        except Exception:
            return FallbackAdmissionResult(
                admitted=False, model_name=mk, reason="policy_unavailable"
            )

    prefs = (
        {
            k: v
            for k, v in model_pref.items()
            if k not in ("custom_models", "custom_providers")
        }
        if isinstance(model_pref, Mapping)
        else {}
    )

    live_route: RouteFingerprint | None = None
    try:
        _resolve_route = resolve_route_fn or resolve_live_route_fingerprint
        live_route = await _resolve_route(
            mk,
            user_id=subj,
            model_pref=prefs or None,
            ignore_custom_models=True,
            conn=conn,
        )
    except HTTPException as exc:
        return FallbackAdmissionResult(
            admitted=False,
            model_name=mk,
            reason=str(
                (exc.detail or {}).get("code")
                if isinstance(exc.detail, Mapping)
                else "route_check_failed"
            ),
        )
    except Exception:
        live_route = None

    billing, _ = _classify_candidate_billing(mk, prefs=prefs, ignore_custom_models=True)
    if live_route is not None and live_route.billing:
        rb = live_route.billing.lower()
        if rb == "subscription":
            billing = "oauth"
        elif rb in ("cash", "platform", "oauth"):
            billing = rb

    allowed_ok, policy_reason = _policy_allows_model(
        effective_policy,
        mk,
        billing,
        model_pref=prefs,
        ignore_custom_models=True,
    )
    if not allowed_ok:
        return FallbackAdmissionResult(
            admitted=False,
            model_name=mk,
            reason=policy_reason,
            billing=billing,
            route=live_route,
        )

    # Gate 3: Strict admission-subject / billing-payer unity & $0 OAuth-only gate
    if payer_user_id is not None and eff_payer != subj:
        return FallbackAdmissionResult(
            admitted=False,
            model_name=mk,
            reason="payer_subject_mismatch",
            billing=billing,
            route=live_route,
        )

    if billing != "oauth":
        return FallbackAdmissionResult(
            admitted=False,
            model_name=mk,
            reason="non_subscription_fallback_disabled",
            billing=billing,
            route=live_route,
        )

    # Gate 4: Live OAuth subscription availability probe (skip candidates in any active hard
    # cooldown; capacity_unavailable stays admitted with capacity_cooled=True so callers
    # deprioritize it behind healthy candidates without dropping it into cash fallback).
    _avail_fn = availability_fn or inspect_subscription_availability
    avail_kwargs: dict[str, Any] = {
        "prefs": prefs or None,
        "ignore_custom_models": True,
        "include_any_cooldown": True,
    }
    if include_capacity_cooldown:
        avail_kwargs["include_capacity_cooldown"] = True
    avail = await _avail_fn(
        subj,
        mk,
        **avail_kwargs,
    )
    if not avail.available:
        if avail.kind == "capacity_unavailable":
            return FallbackAdmissionResult(
                admitted=True,
                model_name=mk,
                reason=avail.refusal_code or avail.kind,
                billing=billing,
                route=live_route,
                capacity_cooled=True,
            )
        return FallbackAdmissionResult(
            admitted=False,
            model_name=mk,
            reason=avail.refusal_code or avail.kind or "subscription_unavailable",
            billing=billing,
            route=live_route,
        )

    return FallbackAdmissionResult(
        admitted=True,
        model_name=mk,
        billing=billing,
        route=live_route,
        capacity_cooled=False,
    )


# ---------------------------------------------------------------------------
# 6. User-visible notice formatting
# ---------------------------------------------------------------------------


def _utc_now() -> datetime:
    """Return current UTC timestamp (separated for deterministic clock injection in tests)."""
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_record_reset_at(record: Mapping[str, Any]) -> datetime | None:
    if "provider_reset_at" in record:
        return _parse_iso_or_epoch(record.get("provider_reset_at"))
    return _parse_iso_or_epoch(record.get("reset_at"))


def _normalize_notice_kind(
    value: Any,
) -> (
    Literal[
        "oauth_auth_unavailable",
        "subscription_capacity_unavailable",
        "subscription_quota_exhausted",
    ]
    | None
):
    if not isinstance(value, str):
        return None
    norm = value.strip()
    if norm in ("oauth_auth_unavailable", "auth_unavailable"):
        return "oauth_auth_unavailable"
    if norm in ("subscription_capacity_unavailable", "capacity_unavailable"):
        return "subscription_capacity_unavailable"
    if norm in ("subscription_quota_exhausted", "quota_cooldown"):
        return "subscription_quota_exhausted"
    return None


def _resolve_record_notice_kind(
    record: Mapping[str, Any] | None,
) -> Literal[
    "oauth_auth_unavailable",
    "subscription_capacity_unavailable",
    "subscription_quota_exhausted",
]:
    """Resolve notice category from a fallback record.

    Prefers the persisted ``notice_kind`` determined at probe/switch time so
    provider-specific auth error codes (e.g. ``missing_refresh_token`` from
    ``needs_reauth``) are never misclassified as quota cooldown on re-render.
    Falls back to inferring from ``reason`` only for legacy records without
    ``notice_kind``.
    """
    if isinstance(record, Mapping):
        persisted = _normalize_notice_kind(record.get("notice_kind"))
        if persisted is not None:
            return persisted
        reason = record.get("reason")
        # Legacy records (written before `notice_kind` was stored): quota reasons are a
        # closed set, so anything credential-shaped (e.g. `missing_refresh_token`,
        # `needs_reauth`, `invalid_grant`) is read as an authorization problem.
        if isinstance(reason, str) and reason not in _QUOTA_NOTICE_REASONS and (
            any(part in reason.lower() for part in ("auth", "token", "grant", "credential", "revoked"))
        ):
            return "oauth_auth_unavailable"
        return ChannelTurnQuotaFallbackController._reason_to_notice_kind(reason)
    return "subscription_quota_exhausted"


_QUOTA_NOTICE_REASONS: frozenset[str] = frozenset(
    {"plan_limit", "quota_exceeded", "out_of_credit", "plan_excludes", "rate_limited"}
)


def format_unattended_quota_notice(
    kind: str,
    *,
    model_name: str,
    reset_at: datetime | None = None,
    fallback_model: str | None = None,
    now: datetime | None = None,
) -> str:
    """Format accurate user-visible notice distinguishing auth failure vs quota cooldown."""
    label = model_name or "当前订阅模型"
    if kind == "oauth_auth_unavailable":
        if fallback_model:
            return f"{label} 的登录授权已失效，本次已改用 {fallback_model}；请到设置里重新连接授权。"
        return f"{label} 的登录授权已失效，需要到设置里重新连接授权后才能继续运行。"
    if kind in ("subscription_capacity_unavailable", "capacity_unavailable"):
        if fallback_model:
            return f"{label} 订阅模型暂时没有容量，本次已改用 {fallback_model}。"
        return f"{label} 订阅模型暂时没有容量，请稍后重试或切换可用模型。"
    now_utc = _ensure_utc(now) if now is not None else _utc_now()
    reset_utc = _ensure_utc(reset_at) if reset_at is not None else None
    # A provider reset time that has already passed is not an "expected recovery" time.
    if reset_utc is not None and reset_utc > now_utc:
        when = reset_utc.astimezone(_HKT).strftime("%Y-%m-%d %H:%M") + " HKT"
        if fallback_model:
            return f"{label} 订阅额度已用完（预计 {when} 恢复），本次已改用 {fallback_model}。"
        return f"{label} 订阅额度已用完，预计 {when} 恢复。"
    if fallback_model:
        return f"{label} 订阅额度已用完（恢复时间未知），本次已改用 {fallback_model}。"
    return f"{label} 订阅额度已用完（恢复时间未知），请稍后重试或切换可用模型。"


def _resolve_notice_timezone() -> Any:
    """Resolve deployment display timezone for channel notices (default Asia/Shanghai / HKT)."""
    try:
        from zoneinfo import ZoneInfo

        from src.dalton.settings import get_dalton_config

        tz_name = str(get_dalton_config().timezone or "").strip()
        if tz_name:
            return ZoneInfo(tz_name)
    except Exception:
        pass
    return _HKT


def _resolve_model_display_name(model_name: str | None) -> str:
    """Return human-readable display name from manifest/overlay, falling back to raw key."""
    raw = str(model_name or "").strip()
    if not raw:
        return "当前订阅模型"
    try:
        from src.llms.llm import LLM as LLMFactory

        entry = LLMFactory.get_model_config().get_model_config(raw) or {}
        shown = entry.get("display_name")
        if isinstance(shown, str) and shown.strip():
            return shown.strip()
    except Exception:
        pass
    return raw


def format_channel_quota_fallback_notice(
    *,
    original_model: str,
    fallback_model: str,
    kind: str = "subscription_quota_exhausted",
    reset_at: datetime | None = None,
    now: datetime | None = None,
    tz: Any = None,
) -> str:
    """Format plain-text Chinese first-line notice for channel chat single-turn fallback.

    Contains no Markdown markup. Includes original model display name, reason, estimated
    recovery time (omitted when unavailable), and fallback model display name.
    """
    orig_label = _resolve_model_display_name(original_model)
    fb_label = _resolve_model_display_name(fallback_model)
    if kind == "oauth_auth_unavailable":
        return f"（注：{orig_label} 订阅授权暂不可用，本条由 {fb_label} 代答）"
    if kind in ("subscription_capacity_unavailable", "capacity_unavailable"):
        return f"（注：{orig_label} 订阅模型暂时没有容量，本条由 {fb_label} 代答）"
    now_utc = _ensure_utc(now) if now is not None else _utc_now()
    reset_utc = _ensure_utc(reset_at) if reset_at is not None else None
    # A provider reset time that has already passed is not an "expected recovery" time.
    if reset_utc is not None and reset_utc > now_utc:
        target_tz = tz or _resolve_notice_timezone()
        reset_local = reset_utc.astimezone(target_tz)
        now_local = now_utc.astimezone(target_tz)
        when = (
            reset_local.strftime("%H:%M")
            if reset_local.date() == now_local.date()
            else reset_local.strftime("%m-%d %H:%M")
        )
        return f"（注：{orig_label} 订阅额度冷却中，预计 {when} 恢复，本条由 {fb_label} 代答）"
    return f"（注：{orig_label} 订阅额度冷却中，本条由 {fb_label} 代答）"


def format_channel_fallback_notice_from_record(
    record: Mapping[str, Any] | None,
    *,
    default_original_model: str | None = None,
    now: datetime | None = None,
    tz: Any = None,
) -> str | None:
    """Render a channel fallback notice from structured record fields at send time.

    Re-formats from ``original_model``, ``fallback_model``, ``reason``, and
    ``provider_reset_at`` / ``reset_at`` against ``now`` so a provider recovery time
    that has elapsed between switch time and delivery time is never surfaced.
    Falls back to a pre-rendered ``notice`` only for minimal/legacy records that carry
    an explicit ``notice`` without structured ``reset_at`` / ``provider_reset_at``.
    """
    if not isinstance(record, Mapping):
        return None
    orig_model = (
        str(record.get("original_model") or "").strip()
        or str(default_original_model or "").strip()
    )
    fb_model = str(record.get("fallback_model") or "").strip()
    raw_notice = record.get("notice")
    cached_notice = (
        raw_notice.strip()
        if isinstance(raw_notice, str) and raw_notice.strip()
        else None
    )
    has_structured_reset = "provider_reset_at" in record or "reset_at" in record
    has_structured_kind = _normalize_notice_kind(record.get("notice_kind")) is not None
    if orig_model and fb_model and (has_structured_reset or has_structured_kind or cached_notice is None):
        kind = _resolve_record_notice_kind(record)
        reset_at = _extract_record_reset_at(record)
        return format_channel_quota_fallback_notice(
            original_model=orig_model,
            fallback_model=fb_model,
            kind=kind,
            reset_at=reset_at,
            now=now,
            tz=tz,
        )
    return cached_notice


CHANNEL_FALLBACK_NOTICE_KEY_PREFIX = "notice:model_fallback:"


def build_channel_fallback_notice_delivery_key(
    *,
    thread_id: str | None,
    turn_id: str | None,
    fallback_model: str | None,
) -> str | None:
    """Build deterministic standalone notice delivery key from thread, turn, and fallback model."""
    clean_model = str(fallback_model or "").strip().replace(":", "_")
    if not clean_model:
        return None
    clean_thread = str(thread_id or "").strip().replace(":", "_") or "unknown"
    clean_turn = str(turn_id or "").strip() or "unknown"
    return f"{CHANNEL_FALLBACK_NOTICE_KEY_PREFIX}{clean_thread}:{clean_turn}:{clean_model}"


def extract_reset_at_from_exception(exc: BaseException | None) -> datetime | None:
    """Extract structured quota recovery timestamp from an exception chain, if available."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if not getattr(current, "_dalton_reset_at_synthetic", False):
            provider_reset = getattr(current, "_dalton_provider_reset_at", None)
            if provider_reset is not None:
                parsed_pr = _parse_iso_or_epoch(provider_reset)
                if parsed_pr is not None:
                    return parsed_pr
            refusal = read_refusal(current)
            if refusal is not None and getattr(refusal, "until", None) is not None:
                parsed = _parse_iso_or_epoch(refusal.until)
                if parsed is not None:
                    return parsed
            exp = getattr(current, "expires_at", None)
            parsed_exp = _parse_iso_or_epoch(exp)
            if parsed_exp is not None:
                return parsed_exp
        current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
    return None


def _is_terminal_auth_exception(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    if is_terminal_auth_http_error(exc):
        return True
    from src.server.services.oauth_health import OAuthReauthRequired
    from src.server.services.oauth_protocol import OAuthPlanNoApiAccess

    if isinstance(exc, (OAuthReauthRequired, OAuthPlanNoApiAccess)):
        return True
    refusal = read_refusal(exc)
    if refusal is not None and refusal.reason == "invalid_key":
        return True
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and status == 401:
        return True
    cause = getattr(exc, "__cause__", None)
    if isinstance(cause, BaseException) and cause is not exc:
        return _is_terminal_auth_exception(cause)
    return False


# ---------------------------------------------------------------------------
# 7. Per-turn channel chat mid-turn $0 subscription fallback controller
# ---------------------------------------------------------------------------


class ChannelTurnQuotaFallbackController:
    """Per-turn controller for single-turn ``$0`` subscription fallback on channel human chats.

    Attached strictly to ``AgentConfig`` on trusted Feishu/WeChat/Discord human chat turns
    when ``is_channel_quota_fallback_enabled`` is True. Never attached for web turns.
    """

    def __init__(
        self,
        *,
        user_id: str,
        payer_user_id: str | None = None,
        platform: str,
        original_model: str | None = None,
        model_pref: Mapping[str, Any] | None = None,
        is_byok: bool = False,
        reasoning_effort: str | None = None,
        fast_mode: bool | None = None,
        initial_record: Mapping[str, Any] | None = None,
        acquire_candidate_fn: Any = None,
        resolve_client_fn: Any = None,
    ) -> None:
        self.user_id = str(user_id or "").strip()
        self.payer_user_id = str(payer_user_id or self.user_id).strip()
        self.platform = str(platform or "").strip().lower()
        self.original_model = str(original_model or "").strip() or None
        self.model_pref: dict[str, Any] = (
            {
                k: v
                for k, v in model_pref.items()
                if k not in ("custom_models", "custom_providers")
            }
            if isinstance(model_pref, Mapping)
            else {}
        )
        self.is_byok = bool(is_byok)
        self.reasoning_effort = reasoning_effort
        self.fast_mode = fast_mode
        self.active_record: dict[str, Any] | None = (
            dict(initial_record) if isinstance(initial_record, Mapping) else None
        )
        self.active_candidate: tuple[str, Any] | None = None
        self.emitted_notice_keys: set[str] = set()
        self.cleared_by_original_model: bool = False
        self._original_failure_captured: bool = False
        self._original_failure_model: str | None = self.original_model
        self._original_failure_reset_at: datetime | None = None
        self._original_failure_reason: str | None = None
        self._original_failure_kind: str = "subscription_quota_exhausted"
        if isinstance(self.active_record, Mapping):
            self._original_failure_captured = True
            self._original_failure_model = (
                str(self.active_record.get("original_model") or "").strip()
                or self.original_model
            )
            self._original_failure_reset_at = _extract_record_reset_at(
                self.active_record
            )
            raw_reason = self.active_record.get("reason")
            self._original_failure_reason = (
                str(raw_reason).strip()
                if isinstance(raw_reason, str) and raw_reason.strip()
                else None
            )
            self._original_failure_kind = _resolve_record_notice_kind(
                self.active_record
            )
        self.tried_models: set[str] = set()
        if self.original_model:
            self.tried_models.add(self.original_model)
        if isinstance(self.active_record, Mapping):
            for _k in ("original_model", "fallback_model"):
                _v = str(self.active_record.get(_k) or "").strip()
                if _v:
                    self.tried_models.add(_v)
        self.failed_cooldown_keys: list[str] = []
        self._acquire_candidate_fn = acquire_candidate_fn
        self._resolve_client_fn = resolve_client_fn

    @staticmethod
    def _reason_to_notice_kind(reason: Any) -> str:
        if reason in (
            "oauth_reauth_required",
            "oauth_required",
            "oauth_plan_no_api_access",
            "invalid_key",
            "oauth_auth_unavailable",
        ):
            return "oauth_auth_unavailable"
        if reason in (
            "capacity_exhausted_503",
            "capacity_unavailable",
            "subscription_capacity_unavailable",
        ):
            return "subscription_capacity_unavailable"
        return "subscription_quota_exhausted"

    def current_notice(
        self,
        *,
        now: datetime | None = None,
        tz: Any = None,
    ) -> str | None:
        if not isinstance(self.active_record, Mapping):
            return None
        return format_channel_fallback_notice_from_record(
            self.active_record,
            default_original_model=self._original_failure_model or self.original_model,
            now=now,
            tz=tz,
        )

    def current_fallback_model(self) -> str | None:
        if isinstance(self.active_record, Mapping):
            raw = self.active_record.get("fallback_model")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        return None

    def current_notice_delivery(
        self,
        *,
        thread_id: str | None,
        run_id: str | None,
        now: datetime | None = None,
        tz: Any = None,
    ) -> tuple[str, str] | None:
        """Return ``(delivery_key, notice_text)`` for the active fallback model, if any."""
        notice = self.current_notice(now=now, tz=tz)
        fb_model = self.current_fallback_model()
        if not notice or not fb_model:
            return None
        key = build_channel_fallback_notice_delivery_key(
            thread_id=thread_id,
            turn_id=run_id,
            fallback_model=fb_model,
        )
        if not key:
            return None
        return key, notice

    def is_notice_emitted(self, delivery_key: str | None) -> bool:
        return bool(delivery_key and delivery_key in self.emitted_notice_keys)

    def mark_notice_emitted(self, delivery_key: str | None) -> None:
        if delivery_key:
            self.emitted_notice_keys.add(delivery_key)

    def record_notice_delivery_result(
        self,
        delivery_key: str | None,
        response: Mapping[str, Any] | None,
    ) -> bool:
        """Mark *delivery_key* emitted only on confirmed non-duplicate gateway delivery."""
        if not delivery_key or not isinstance(response, Mapping):
            return False
        status = str(response.get("status") or "").strip().lower()
        is_duplicate = bool(response.get("duplicate"))
        if status in ("sent", "partial") and not is_duplicate:
            self.emitted_notice_keys.add(delivery_key)
            return True
        return False

    async def _build_candidate_client(self, candidate_model: str) -> Any | None:
        if self._resolve_client_fn is not None:
            return await self._resolve_client_fn(candidate_model)

        from ptc_agent.config.agent import CredentialSource
        from src.server.services.account import require_policy
        from src.server.services.llm.clients import resolve_model_client
        from src.server.services.llm.config import resolve_turn_tuning
        from src.server.services.llm.clients import _tier_for

        policy = await require_policy(self.user_id)
        tuning = resolve_turn_tuning(
            self.model_pref,
            candidate_model,
            reasoning_effort=self.reasoning_effort,
            fast_mode=self.fast_mode,
        )
        resolved = await resolve_model_client(
            self.user_id,
            candidate_model,
            is_byok=self.is_byok,
            cache_key=None,
            allow_platform_fallback=False,
            service_tier=_tier_for(tuning.fast_mode),
            reasoning_effort=tuning.reasoning_effort,
            policy=policy,
            _pref_cache=self.model_pref,
            ignore_custom_models=True,
        )
        if resolved is None or resolved.client is None:
            return None
        if resolved.credential_source != CredentialSource.OAUTH:
            return None
        return resolved.client

    @staticmethod
    def _client_billing_type(client: Any) -> str | None:
        meta = getattr(client, "metadata", None)
        if isinstance(meta, Mapping):
            val = meta.get("billing_type")
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
        call_meta = getattr(client, "_call_metadata", None)
        if isinstance(call_meta, Mapping):
            val = call_meta.get("billing_type")
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
        return None

    async def resolve_mid_turn_fallback(
        self,
        *,
        primary_name: str,
        primary_client: Any,
        exc: BaseException,
        tried_models: Iterable[str] = (),
    ) -> tuple[str, Any, dict[str, Any]] | None:
        """Select the next admitted ``$0`` subscription candidate on terminal quota/auth failure.

        Returns ``(candidate_name, candidate_client, record)`` or ``None`` if the failure is
        not a terminal quota/auth trigger or no ``$0`` subscription candidate is available.
        """
        if _is_real_http_5xx(exc):
            return None
        if not is_quota_or_auth_switch_trigger(exc):
            return None

        primary_billing = self._client_billing_type(primary_client)
        if primary_billing is not None and primary_billing != "oauth":
            return None
        if primary_billing is None and not is_verified_system_subscription_model(primary_name):
            return None

        tried = set(self.tried_models)
        tried.update(str(m).strip() for m in tried_models if str(m).strip())
        if primary_name:
            clean_primary = str(primary_name).strip()
            tried.add(clean_primary)
            self.tried_models.add(clean_primary)
        if self.original_model:
            tried.add(self.original_model)

        if primary_client is not None and primary_name:
            try:
                from src.ptc_agent.agent.middleware.model_resilience import quota_redis_key

                ckey = quota_redis_key(primary_name, primary_client, user_id=self.user_id)
                if ckey and ckey not in self.failed_cooldown_keys:
                    self.failed_cooldown_keys.append(ckey)
            except Exception:
                pass
        skip_keys = list(self.failed_cooldown_keys)

        candidates = resolve_unattended_fallback_chain(
            primary_model=primary_name,
            skip_cooldown_keys=skip_keys,
            user_id=self.user_id,
            ignore_custom_models=True,
        )
        if not candidates:
            return None

        acquire_fn = self._acquire_candidate_fn or acquire_fallback_candidate_live
        if not self._original_failure_captured:
            first_reset_at = extract_reset_at_from_exception(exc)
            first_is_auth = _is_terminal_auth_exception(exc)
            first_kind = (
                "oauth_auth_unavailable" if first_is_auth else "subscription_quota_exhausted"
            )
            first_refusal = read_refusal(exc)
            first_reason = (
                first_refusal.reason
                if first_refusal is not None and getattr(first_refusal, "reason", None)
                else first_kind
            )
            self._original_failure_model = self.original_model or primary_name
            self._original_failure_reset_at = first_reset_at
            self._original_failure_reason = first_reason
            self._original_failure_kind = first_kind
            self._original_failure_captured = True

        orig_model = self._original_failure_model or self.original_model or primary_name
        reset_at = self._original_failure_reset_at
        kind = self._original_failure_kind
        reason_code = self._original_failure_reason or kind

        for cand in candidates:
            if cand in tried:
                continue
            admission = await acquire_fn(
                subject_user_id=self.user_id,
                payer_user_id=self.payer_user_id,
                candidate_model=cand,
                ignore_custom_models=True,
                model_pref=self.model_pref,
            )
            if not admission.admitted:
                logger.debug(
                    "[CHANNEL_QUOTA_FALLBACK] Candidate %r rejected by live admission (%s)",
                    cand,
                    admission.reason,
                )
                continue
            try:
                cand_client = await self._build_candidate_client(cand)
            except Exception:
                logger.debug(
                    "[CHANNEL_QUOTA_FALLBACK] Candidate %r client build failed",
                    cand,
                    exc_info=True,
                )
                continue
            if cand_client is None:
                continue
            cand_billing = self._client_billing_type(cand_client)
            if cand_billing is not None and cand_billing != "oauth":
                logger.debug(
                    "[CHANNEL_QUOTA_FALLBACK] Skipping non-oauth candidate client %r (%s)",
                    cand,
                    cand_billing,
                )
                continue
            record: dict[str, Any] = {
                "scope": "channel_chat",
                "platform": self.platform,
                "original_model": orig_model,
                "fallback_model": cand,
                "provider": admission.route.provider if admission.route else None,
                "reason": reason_code,
                "notice_kind": kind,
                "reset_at": reset_at.isoformat() if reset_at is not None else None,
                "notice": format_channel_quota_fallback_notice(
                    original_model=orig_model,
                    fallback_model=cand,
                    kind=kind,
                    reset_at=reset_at,
                ),
            }
            if admission.route is not None:
                record["selected_route"] = route_fingerprint_to_dict(admission.route)
            return cand, cand_client, record

        return None

    def record_switch_succeeded(
        self,
        *,
        cand_name: str,
        cand_client: Any,
        record: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Record a successful mid-turn switch onto ``(cand_name, cand_client)``."""
        self.cleared_by_original_model = False
        self.active_candidate = (cand_name, cand_client)
        self.tried_models.add(str(cand_name).strip())
        merged = dict(record)
        merged["fallback_model"] = cand_name
        if self._original_failure_captured:
            # Always preserve the user's true original model A, its failure reason, and its
            # recovery time (staying None when A's recovery time is unknown — never borrowing B's).
            orig = self._original_failure_model or str(merged.get("original_model") or "")
            orig_reset = self._original_failure_reset_at
            orig_reason = self._original_failure_reason or merged.get("reason")
            orig_kind = self._original_failure_kind
            merged["original_model"] = orig
            merged["reset_at"] = orig_reset.isoformat() if orig_reset is not None else None
            merged["reason"] = orig_reason
            merged["notice_kind"] = orig_kind
            merged["notice"] = format_channel_quota_fallback_notice(
                original_model=orig,
                fallback_model=cand_name,
                kind=orig_kind,
                reset_at=orig_reset,
            )
        elif self.active_record is not None:
            orig = str(self.active_record.get("original_model") or merged.get("original_model") or "")
            orig_reset = _extract_record_reset_at(self.active_record)
            orig_reason = self.active_record.get("reason") or merged.get("reason")
            orig_kind = (
                _normalize_notice_kind(self.active_record.get("notice_kind"))
                or _normalize_notice_kind(merged.get("notice_kind"))
                or self._reason_to_notice_kind(orig_reason)
            )
            merged["original_model"] = orig
            merged["reset_at"] = orig_reset.isoformat() if orig_reset is not None else None
            merged["reason"] = orig_reason
            merged["notice_kind"] = orig_kind
            merged["notice"] = format_channel_quota_fallback_notice(
                original_model=orig,
                fallback_model=cand_name,
                kind=orig_kind,
                reset_at=orig_reset,
            )
        self.active_record = merged
        logger.warning(
            "[CHANNEL_QUOTA_FALLBACK] platform=%s user=%s primary=%r -> fallback=%r (reason=%s)",
            self.platform,
            self.user_id,
            merged.get("original_model"),
            cand_name,
            merged.get("reason"),
        )
        return merged

    def record_model_answered(self, model_name: str | None) -> None:
        """Align the active notice with the model that actually completed the answer.

        If the user's original model recovered and completed the answer, clear the
        fallback record and remove the notice. If a different fallback model completed
        the answer, update the notice to reflect that model.
        """
        ans_model = str(model_name or "").strip()
        if not ans_model:
            return
        true_orig = (
            self._original_failure_model
            or (
                str(self.active_record.get("original_model") or "").strip()
                if isinstance(self.active_record, Mapping)
                else ""
            )
            or self.original_model
        )
        if true_orig and ans_model == true_orig:
            self.active_record = None
            self.active_candidate = None
            self.cleared_by_original_model = True
            self._original_failure_captured = False
            self._original_failure_reset_at = None
            self._original_failure_reason = None
            self._original_failure_kind = "subscription_quota_exhausted"
            return
        if isinstance(self.active_record, Mapping) and self.active_record.get("fallback_model") != ans_model:
            updated = dict(self.active_record)
            updated["fallback_model"] = ans_model
            eff_reset = (
                self._original_failure_reset_at
                if self._original_failure_captured
                else _extract_record_reset_at(updated)
            )
            updated["reset_at"] = eff_reset.isoformat() if eff_reset is not None else None
            kind = (
                self._original_failure_kind
                if self._original_failure_captured
                else _resolve_record_notice_kind(updated)
            )
            updated["notice_kind"] = kind
            updated["notice"] = format_channel_quota_fallback_notice(
                original_model=true_orig or ans_model,
                fallback_model=ans_model,
                kind=kind,
                reset_at=eff_reset,
            )
            self.active_record = updated
