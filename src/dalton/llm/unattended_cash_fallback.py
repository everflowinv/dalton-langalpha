"""Unattended-turn cash model fallback, pre-dispatch lease, and daily admin notice."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal

import httpx
from fastapi import HTTPException
from psycopg.rows import dict_row

from src.dalton.budget.port import LOCAL_PORT
from src.dalton.budget.service import (
    _local_day_bounds,
    default_unattended_cash_daily_cap_usd,
    resolve_user_budget_config,
)
from src.dalton.capabilities import (
    CapabilityId,
    has_capability,
    is_channel_target_enabled,
)
from src.dalton.company_identity import is_company_system_user
from src.dalton.llm.unattended_fallback import (
    _policy_allows_model,
    _resolve_model_display_name,
    build_quota_cooldown_key,
)
from src.dalton.settings import (
    get_dalton_channel_gateway_url,
    get_internal_service_token,
    get_unattended_cash_fallback_models,
    is_unattended_cash_fallback_enabled,
)
from src.ptc_agent.agent.middleware.credit_gate import LeaseVerdict
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

DAILY_ADMIN_NOTICE_KEY_PREFIX = "notice:ucash_daily:"
_DAILY_NOTICE_TIMEOUT_S = 5.0


def _get_model_config(model_config: Any = None) -> Any:
    if model_config is not None:
        return model_config
    from src.llms.llm import LLM as LLMFactory

    return LLMFactory.get_model_config()


def _load_catalog_once(
    *,
    model_config: Any = None,
    dalton_meta: Mapping[str, Any] | None = None,
    need_dalton_meta: bool = True,
) -> tuple[Any, Mapping[str, Any] | None]:
    """Load ``(model_config, dalton_meta)`` once at the start of a candidate scan."""
    from src.dalton.services.team_model_catalog.billing import _SCOPED_DALTON_META

    mc = _get_model_config(model_config)
    eff_meta: Mapping[str, Any] | None = (
        dalton_meta if isinstance(dalton_meta, Mapping) else _SCOPED_DALTON_META.get()
    )
    if need_dalton_meta and not isinstance(eff_meta, Mapping):
        try:
            from src.dalton.llm.overlay import load_dalton_meta

            eff_meta = load_dalton_meta() or {}
        except Exception:
            eff_meta = {}
    return mc, eff_meta


def _call_deployment_key(provider: str, *, model_config: Any = None) -> str | None:
    from src.server.services.llm.config import deployment_key

    return deployment_key(provider, model_config=model_config)


def resolve_unattended_cash_fallback_provider(
    model_name: str,
    *,
    model_config: Any = None,
) -> str:
    """Resolve the provider ID for ``model_name`` from the model catalog."""
    target = str(model_name or "").strip()
    if not target:
        return ""
    try:
        mc = _get_model_config(model_config)
        entry = mc.get_model_config(target) if mc is not None else None
        if isinstance(entry, Mapping):
            provider = str(entry.get("provider") or "").strip()
            if provider:
                return provider
    except Exception:
        pass
    return ""


def is_cash_catalog_model(
    model_name: str,
    *,
    model_config: Any = None,
    dalton_meta: Mapping[str, Any] | None = None,
) -> bool:
    """Return True iff ``model_name`` is a catalog pay-as-you-go API model (not subscription/OAuth/coding plan)."""
    mk = str(model_name or "").strip()
    if not mk:
        return False
    try:
        from src.dalton.services.team_model_catalog.billing import resolve_model_billing
        from src.llms.claude_code import SDK as CLAUDE_CODE_SDK

        mc = _get_model_config(model_config)
        entry = mc.get_model_config(mk) if mc is not None else None
        if not isinstance(entry, Mapping):
            return False
        provider = str(entry.get("provider") or "").strip()
        if not provider:
            return False
        get_pinfo = getattr(mc, "get_provider_info", None)
        if callable(get_pinfo):
            pinfo = get_pinfo(provider) or {}
            if isinstance(pinfo, Mapping):
                if pinfo.get("sdk") == CLAUDE_CODE_SDK:
                    return False
                if (
                    str(pinfo.get("access_type") or "").strip().lower()
                    in ("oauth", "coding_plan")
                ):
                    return False
        return (
            resolve_model_billing(
                model_key=mk,
                provider=provider,
                model_config=mc,
                dalton_meta=dalton_meta,
            )
            == "cash"
        )
    except Exception:
        return False


def _is_provider_disabled(
    provider: str,
    *,
    model_config: Any = None,
) -> bool:
    """Check whether ``provider`` (or its parent) is disabled via the runtime kill switch."""
    prov = str(provider or "").strip()
    if not prov:
        return True
    try:
        from src.dalton.llm.providers import (
            ProviderDisabledError,
            ensure_provider_enabled,
        )

        parent_provider: str | None = None
        if model_config is not None:
            get_parent = getattr(model_config, "get_parent_provider", None)
            if callable(get_parent):
                raw_parent = get_parent(prov)
                if isinstance(raw_parent, str) and raw_parent.strip():
                    parent_provider = raw_parent.strip()
            if not parent_provider:
                get_pinfo = getattr(model_config, "get_provider_info", None)
                if callable(get_pinfo):
                    pinfo = get_pinfo(prov)
                    if isinstance(pinfo, Mapping):
                        raw_p = pinfo.get("parent_provider")
                        if isinstance(raw_p, str) and raw_p.strip():
                            parent_provider = raw_p.strip()
        ensure_provider_enabled(prov, parent_provider=parent_provider)
        return False
    except ProviderDisabledError:
        return True
    except Exception:
        logger.debug(
            "[UNATTENDED_CASH_FALLBACK] Provider disabled check failed for provider=%s; treating as unavailable",
            prov,
            exc_info=True,
        )
        return True


def resolve_cash_fallback_candidates(
    *,
    model_pref: Mapping[str, Any] | None = None,
    model_config: Any = None,
    configured_models: Sequence[str] | None = None,
    dalton_meta: Mapping[str, Any] | None = None,
) -> list[str]:
    """Return ordered candidate cash models for unattended fallback.

    Order:
    1. If ``autonomy.unattended_cash_fallback_models`` (or ``configured_models``) is non-empty,
       use ONLY that ordered list (filtered to catalog cash models).
    2. Otherwise: cash models from the turn owner's effective fallback chain (saved
       ``fallback_models`` when present, else deployment ``llm.fallback``) in order,
       followed by remaining visible catalog cash models in catalog order.
    """
    try:
        mc, eff_meta = _load_catalog_once(
            model_config=model_config,
            dalton_meta=dalton_meta,
        )
    except Exception:
        return []
    if mc is None:
        return []

    raw_configured = (
        list(configured_models)
        if configured_models is not None
        else get_unattended_cash_fallback_models()
    )
    explicit: list[str] = []
    seen: set[str] = set()
    for item in raw_configured:
        if not isinstance(item, str):
            continue
        m = item.strip()
        if m and m not in seen:
            seen.add(m)
            explicit.append(m)
    if explicit:
        return [
            m
            for m in explicit
            if is_cash_catalog_model(m, model_config=mc, dalton_meta=eff_meta)
        ]

    ordered: list[str] = []
    seen.clear()

    saved_fallback = (
        model_pref.get("fallback_models") if isinstance(model_pref, Mapping) else None
    )
    if saved_fallback is not None:
        raw_chain: Sequence[Any] = (
            saved_fallback if isinstance(saved_fallback, (list, tuple)) else ()
        )
    else:
        try:
            from src.server.services.llm.config import deployment_llm

            llm_cfg = deployment_llm()
            raw_chain = (
                list(llm_cfg.fallback)
                if llm_cfg is not None and getattr(llm_cfg, "fallback", None)
                else ()
            )
        except Exception:
            raw_chain = ()

    for item in raw_chain:
        if not isinstance(item, str):
            continue
        m = item.strip()
        if not m or m in seen:
            continue
        if is_cash_catalog_model(m, model_config=mc, dalton_meta=eff_meta):
            seen.add(m)
            ordered.append(m)

    llm_cfg_map = getattr(mc, "llm_config", None)
    if isinstance(llm_cfg_map, Mapping):
        for key, entry in llm_cfg_map.items():
            if not isinstance(key, str) or not isinstance(entry, Mapping):
                continue
            m = key.strip()
            if not m or m in seen:
                continue
            if entry.get("visible") is False:
                continue
            if is_cash_catalog_model(m, model_config=mc, dalton_meta=eff_meta):
                seen.add(m)
                ordered.append(m)

    return ordered


@dataclass(frozen=True)
class CashFallbackAdmission:
    """Outcome of selecting a cash fallback model and reserving cash budget."""

    status: Literal[
        "disabled",
        "no_credentials",
        "policy_denied",
        "budget_exhausted",
        "error",
        "eligible",
        "admitted",
    ]
    model_name: str = ""
    verdict: LeaseVerdict | None = None
    subject_id: str = ""
    run_id: str | None = None
    reason: str | None = None
    message: str | None = None

    @property
    def admitted(self) -> bool:
        return self.status == "admitted"


def unattended_cash_fallback_display_name(
    model_name: str | None = None,
) -> str:
    """Return human-readable display name for the selected cash fallback model."""
    target = str(model_name or "").strip()
    if not target:
        return ""
    shown = _resolve_model_display_name(target)
    if shown and shown != target:
        return shown
    return shown or target


def build_daily_admin_notice_delivery_key(
    budget_day: str,
    subject_id: str,
) -> str:
    """Build deterministic per-(subject, budget_day) delivery key for ``dalton_channel_deliveries``."""
    return f"{DAILY_ADMIN_NOTICE_KEY_PREFIX}{budget_day}:{subject_id}"


def format_daily_admin_cash_fallback_notice(
    *,
    subject_id: str,
    cap_usd: Decimal | float,
    model_name: str | None = None,
    task_label: str | None = None,
) -> str:
    """Format the once-per-day-per-subject primary-admin DM notice."""
    display_name = unattended_cash_fallback_display_name(model_name)
    is_company = is_company_system_user(subject_id)
    subject_prefix = "公司定时任务" if is_company else "个人无人值守任务"
    clean_task = str(task_label or "").strip()
    task_part = f"{subject_prefix}（{clean_task}）" if clean_task else subject_prefix
    cap_dec = Decimal(str(cap_usd))
    model_part = f"按量模型 {display_name}" if display_name else "按量模型"
    return (
        f"【现金保底提醒】全部 $0 订阅冷却中，{task_part}今日已启用{model_part}"
        f"（今日保底上限 ${cap_dec:.2f}）。该主体今日仅提醒此 1 次。"
    )


def format_cash_fallback_summary_line(
    *,
    charge_usd: Decimal | float | None,
    model_name: str | None = None,
) -> str:
    """Format the first-line summary/delivery notice for cash fallback runs."""
    display_name = unattended_cash_fallback_display_name(model_name)
    model_part = f"按量模型 {display_name} " if display_name else "按量模型"
    if charge_usd is not None:
        amount = Decimal(str(charge_usd))
        return (
            f"（注：订阅模型均在冷却，本次由{model_part}完成，"
            f"花费 ${amount:.2f}）"
        )
    return f"（注：订阅模型均在冷却，本次由{model_part}完成）"


async def is_cash_model_in_cooldown(
    user_id: str,
    model_name: str,
    *,
    provider: str,
    allow_platform_fallback: bool = True,
    now: datetime | None = None,
) -> bool:
    """Return True when ``model_name`` has an active Redis cooldown record.

    Reuses ``build_quota_cooldown_key`` (``unattended_fallback.py``) and the same
    Redis expiry check as ``inspect_subscription_availability`` (failing open if
    Redis is unavailable).
    """
    mk = str(model_name or "").strip()
    prov = str(provider or "").strip()
    if not mk or not prov:
        return False

    now_ts = (now or datetime.now(timezone.utc)).timestamp()
    keys: list[str] = []
    if user_id:
        user_key = build_quota_cooldown_key(
            user_id=user_id,
            model_name=mk,
            provider=prov,
            is_custom=False,
        )
        if user_key:
            keys.append(user_key)
    if allow_platform_fallback and str(user_id) != "platform":
        plat_key = build_quota_cooldown_key(
            user_id="platform",
            model_name=mk,
            provider=prov,
            is_custom=False,
        )
        if plat_key and plat_key not in keys:
            keys.append(plat_key)
    if not keys:
        return False

    try:
        from src.utils.cache.redis_cache import get_cache_client

        cache = get_cache_client()
    except Exception:
        return False

    for key in keys:
        try:
            data = await cache.get(key)
        except Exception:
            logger.debug(
                "[UNATTENDED_CASH_FALLBACK] Redis cooldown probe unavailable for key=%s; failing open",
                key,
            )
            continue
        if not isinstance(data, Mapping):
            continue
        expires_at_raw = data.get("expires_at")
        if isinstance(expires_at_raw, (int, float)) and float(expires_at_raw) <= now_ts:
            continue
        return True
    return False


def _has_deployment_cash_model_credentials(
    model_name: str,
    *,
    model_config: Any = None,
) -> bool:
    """Return True iff a deployment-level API key is configured for catalog model ``model_name``."""
    target_model = str(model_name or "").strip()
    if not target_model:
        return False
    mc = _get_model_config(model_config)
    if mc is None or mc.get_model_config(target_model) is None:
        return False
    provider = resolve_unattended_cash_fallback_provider(target_model, model_config=mc)
    if not provider:
        return False
    return bool(_call_deployment_key(provider, model_config=mc))


async def has_cash_model_credentials(
    user_id: str,
    model_name: str,
    *,
    allow_platform_fallback: bool = True,
    allow_byok: bool = True,
    model_config: Any = None,
    _byok_cache: dict[str, Any] | None = None,
) -> bool:
    """Return True iff an admissible credential (BYOK or deployment key) is configured for ``model_name``.

    Checked BEFORE calling ``LOCAL_PORT.acquire`` so installations without configured
    credentials for a candidate — or subagent turns disallowed from using the deployment
    key by the same-payer rule — skip unavailable models cleanly without reserving budget.
    """
    try:
        from src.server.services.llm.byok import walk_byok_candidates

        target_model = str(model_name or "").strip()
        if not target_model:
            return False
        mc = _get_model_config(model_config)
        if mc is None or mc.get_model_config(target_model) is None:
            return False
        provider = resolve_unattended_cash_fallback_provider(target_model, model_config=mc)
        if not provider:
            return False
        if allow_byok:
            walk_kwargs: dict[str, Any] = {}
            if _byok_cache is not None:
                walk_kwargs["_byok_cache"] = _byok_cache
            byok_cfg, _ = await walk_byok_candidates(
                user_id, provider, mc, **walk_kwargs
            )
            if byok_cfg and byok_cfg.get("api_key"):
                return True
        if allow_platform_fallback and _has_deployment_cash_model_credentials(
            target_model, model_config=mc
        ):
            return True
        return False
    except Exception:
        logger.debug(
            "[UNATTENDED_CASH_FALLBACK] Credential probe failed for user=%s model=%s",
            user_id,
            model_name,
            exc_info=True,
        )
        return False


def resolve_first_available_api_model(
    *,
    model_config: Any = None,
    dalton_meta: Mapping[str, Any] | None = None,
) -> str | None:
    """Return the first visible catalog pay-as-you-go API model with deployment credentials.

    Reuses ``resolve_cash_fallback_candidates()`` for catalog ordering and the
    deployment-credential check shared with ``has_cash_model_credentials()``.
    Returns ``None`` when no catalog pay-as-you-go API model has deployment credentials.
    """
    try:
        mc, eff_meta = _load_catalog_once(
            model_config=model_config,
            dalton_meta=dalton_meta,
        )
    except Exception:
        return None
    if mc is None:
        return None

    from src.dalton.llm.role_policy import is_forbidden_for_roles, is_text_only
    from src.dalton.services.team_model_catalog.billing import bind_billing_dalton_meta

    with bind_billing_dalton_meta(eff_meta):
        candidates = resolve_cash_fallback_candidates(
            model_pref={"fallback_models": ()},
            model_config=mc,
            configured_models=(),
            dalton_meta=eff_meta,
        )
        for cand in candidates:
            if is_forbidden_for_roles(cand) or is_text_only(cand):
                continue
            provider = resolve_unattended_cash_fallback_provider(cand, model_config=mc)
            if not provider or _is_provider_disabled(provider, model_config=mc):
                continue
            if _has_deployment_cash_model_credentials(cand, model_config=mc):
                return cand
    return None


async def resolve_first_available_api_model_for_user(
    user_id: str,
    *,
    allow_byok: bool = True,
    allow_platform_fallback: bool = True,
    model_config: Any = None,
    dalton_meta: Mapping[str, Any] | None = None,
) -> str | None:
    """Return the first visible catalog pay-as-you-go API model runnable for ``user_id``.

    Walks catalog candidates in ``resolve_cash_fallback_candidates()`` order and checks
    each candidate via ``has_cash_model_credentials()`` (covering deployment keys and
    team/personal BYOK). Returns ``None`` when no candidate has usable credentials.
    """
    try:
        mc, eff_meta = _load_catalog_once(
            model_config=model_config,
            dalton_meta=dalton_meta,
        )
    except Exception:
        return None
    if mc is None:
        return None

    from src.dalton.llm.role_policy import is_forbidden_for_roles, is_text_only
    from src.dalton.services.team_model_catalog.billing import bind_billing_dalton_meta

    byok_cache: dict[str, Any] = {}
    with bind_billing_dalton_meta(eff_meta):
        candidates = resolve_cash_fallback_candidates(
            model_pref={"fallback_models": ()},
            model_config=mc,
            configured_models=(),
            dalton_meta=eff_meta,
        )
        for cand in candidates:
            if is_forbidden_for_roles(cand) or is_text_only(cand):
                continue
            provider = resolve_unattended_cash_fallback_provider(cand, model_config=mc)
            if not provider or _is_provider_disabled(provider, model_config=mc):
                continue
            if await has_cash_model_credentials(
                user_id,
                cand,
                allow_platform_fallback=allow_platform_fallback,
                allow_byok=allow_byok,
                model_config=mc,
                _byok_cache=byok_cache,
            ):
                return cand
    return None


async def resolve_cash_fallback_allow_byok(
    user_id: str,
    is_byok: bool | None,
    *,
    policy: Any = None,
) -> bool:
    """Resolve effective BYOK allowance matching ``resolve_llm_config``."""
    from src.server.services.account import own_access, require_policy

    if is_byok is False:
        return False

    eff_policy = policy
    if eff_policy is None:
        try:
            eff_policy = await require_policy(user_id)
        except Exception:
            eff_policy = None

    if is_byok is None:
        try:
            own = await own_access(user_id, sign_ins=False, policy=eff_policy)
            if eff_policy is None:
                eff_policy = getattr(own, "policy", None)
            resolved = bool(own.api_keys)
        except Exception:
            logger.debug(
                "[UNATTENDED_CASH_FALLBACK] own_access probe failed for user=%s; disallowing BYOK",
                user_id,
                exc_info=True,
            )
            return False
    else:
        resolved = bool(is_byok)

    if eff_policy is not None and callable(getattr(eff_policy, "byok", None)):
        return bool(eff_policy.byok(resolved))
    return resolved


async def _probe_cash_model_credentials(
    credential_check_fn: Any,
    cred_user: str,
    model_name: str,
    *,
    allow_platform_fallback: bool,
    allow_byok: bool,
    model_config: Any,
    byok_cache: dict[str, Any],
) -> bool:
    fn = credential_check_fn if credential_check_fn is not None else has_cash_model_credentials
    return bool(
        await fn(
            cred_user,
            model_name,
            allow_platform_fallback=allow_platform_fallback,
            allow_byok=allow_byok,
            model_config=model_config,
            _byok_cache=byok_cache,
        )
    )


async def _probe_cash_model_cooldown(
    cooldown_check_fn: Any,
    cred_user: str,
    model_name: str,
    *,
    provider: str,
    allow_platform_fallback: bool,
) -> bool:
    fn = cooldown_check_fn if cooldown_check_fn is not None else is_cash_model_in_cooldown
    return bool(
        await fn(
            cred_user,
            model_name,
            provider=provider,
            allow_platform_fallback=allow_platform_fallback,
        )
    )


def build_cash_budget_exhausted_http_exception(
    verdict: LeaseVerdict,
) -> HTTPException:
    """Build the 429 ``dalton_daily_budget`` HTTPException raised when cash cap is hit."""
    quota = verdict.quota if isinstance(verdict.quota, Mapping) else {}
    msg = str(
        quota.get("message")
        or "无人值守现金保底每日上限已用完，本次任务未启用按量模型。"
    )
    return HTTPException(
        status_code=429,
        detail={
            "type": str(quota.get("type") or "dalton_daily_budget"),
            "message": msg,
            "spent_usd": quota.get("spent_usd"),
            "cap_usd": quota.get("cap_usd"),
            "open_reservations_usd": quota.get("open_reservations_usd"),
        },
    )


async def check_unattended_cash_fallback_eligibility(
    *,
    subject_id: str,
    user_id: str,
    run_id: str | None,
    policy: Any = None,
    model_pref: Mapping[str, Any] | None = None,
    selected_model: str | None = None,
    excluded_models: Sequence[str] | set[str] | frozenset[str] | None = None,
    credential_check_fn: Any = None,
    cooldown_check_fn: Any = None,
    require_policy_fn: Any = None,
    allow_platform_fallback: bool = True,
    allow_byok: bool = True,
    model_config: Any = None,
) -> CashFallbackAdmission:
    """Select the first available cash model and verify non-mutating eligibility.

    Returns ``CashFallbackAdmission(status="eligible", model_name=...)`` when eligible
    to proceed to synchronous lease reservation, or a non-eligible status otherwise.
    """
    if not is_unattended_cash_fallback_enabled():
        return CashFallbackAdmission(status="disabled", subject_id=subject_id, run_id=run_id)

    subj = str(subject_id or user_id or "").strip()
    cred_user = str(user_id or subj).strip()
    if not subj or not run_id:
        return CashFallbackAdmission(
            status="error",
            subject_id=subj,
            run_id=run_id,
            reason="missing_subject_or_run_id",
        )

    forced_model = str(selected_model or "").strip()
    if not allow_platform_fallback and not allow_byok:
        return CashFallbackAdmission(
            status="no_credentials",
            model_name=forced_model,
            subject_id=subj,
            run_id=run_id,
            reason=(
                "cash_model_credentials_missing"
                if forced_model
                else "no_cash_model_available"
            ),
        )

    try:
        mc = _get_model_config(model_config)
    except Exception:
        mc = None
    if mc is None:
        return CashFallbackAdmission(
            status="no_credentials",
            model_name=forced_model,
            subject_id=subj,
            run_id=run_id,
            reason="no_cash_model_available",
        )

    effective_policy = policy
    if effective_policy is None:
        try:
            if require_policy_fn is not None:
                effective_policy = await require_policy_fn(cred_user)
            else:
                from src.server.services.account import require_policy

                effective_policy = await require_policy(cred_user)
        except Exception:
            effective_policy = None

    eff_allow_byok = bool(allow_byok)
    if (
        eff_allow_byok
        and effective_policy is not None
        and callable(getattr(effective_policy, "byok", None))
    ):
        eff_allow_byok = bool(effective_policy.byok(eff_allow_byok))
    if not allow_platform_fallback and not eff_allow_byok:
        return CashFallbackAdmission(
            status="no_credentials",
            model_name=forced_model,
            subject_id=subj,
            run_id=run_id,
            reason=(
                "cash_model_credentials_missing"
                if forced_model
                else "no_cash_model_available"
            ),
        )

    byok_cache: dict[str, Any] = {}

    if forced_model:
        if not is_cash_catalog_model(forced_model, model_config=mc):
            return CashFallbackAdmission(
                status="no_credentials",
                model_name=forced_model,
                subject_id=subj,
                run_id=run_id,
                reason="no_cash_model_available",
            )
        target_provider = resolve_unattended_cash_fallback_provider(
            forced_model, model_config=mc
        )
        if not target_provider or _is_provider_disabled(
            target_provider, model_config=mc
        ):
            return CashFallbackAdmission(
                status="policy_denied",
                model_name=forced_model,
                subject_id=subj,
                run_id=run_id,
                reason="provider_disabled",
            )
        has_cred = await _probe_cash_model_credentials(
            credential_check_fn,
            cred_user,
            forced_model,
            allow_platform_fallback=allow_platform_fallback,
            allow_byok=eff_allow_byok,
            model_config=mc,
            byok_cache=byok_cache,
        )
        if not has_cred:
            return CashFallbackAdmission(
                status="no_credentials",
                model_name=forced_model,
                subject_id=subj,
                run_id=run_id,
                reason="cash_model_credentials_missing",
            )
        if effective_policy is not None:
            allowed_ok, policy_reason = _policy_allows_model(
                effective_policy,
                forced_model,
                "cash",
                model_pref=model_pref,
                ignore_custom_models=True,
            )
            if not allowed_ok:
                return CashFallbackAdmission(
                    status="policy_denied",
                    model_name=forced_model,
                    subject_id=subj,
                    run_id=run_id,
                    reason=policy_reason or "policy_denied",
                )
        return CashFallbackAdmission(
            status="eligible",
            model_name=forced_model,
            subject_id=subj,
            run_id=run_id,
        )

    eff_pref: Mapping[str, Any] | None = model_pref
    if eff_pref is None and not get_unattended_cash_fallback_models():
        try:
            from src.server.services.llm import user_models

            loaded = await user_models.get_model_preference(cred_user)
            eff_pref = loaded if isinstance(loaded, Mapping) else {}
        except Exception:
            eff_pref = {}

    excluded = {
        str(m).strip() for m in (excluded_models or ()) if str(m).strip()
    }
    candidates = resolve_cash_fallback_candidates(
        model_pref=eff_pref,
        model_config=mc,
    )
    for cand in candidates:
        if cand in excluded:
            continue
        provider = resolve_unattended_cash_fallback_provider(cand, model_config=mc)
        if not provider or _is_provider_disabled(provider, model_config=mc):
            continue
        if effective_policy is not None:
            allowed_ok, _ = _policy_allows_model(
                effective_policy,
                cand,
                "cash",
                model_pref=eff_pref,
                ignore_custom_models=True,
            )
            if not allowed_ok:
                continue
        has_cred = await _probe_cash_model_credentials(
            credential_check_fn,
            cred_user,
            cand,
            allow_platform_fallback=allow_platform_fallback,
            allow_byok=eff_allow_byok,
            model_config=mc,
            byok_cache=byok_cache,
        )
        if not has_cred:
            continue
        in_cooldown = await _probe_cash_model_cooldown(
            cooldown_check_fn,
            cred_user,
            cand,
            provider=provider,
            allow_platform_fallback=allow_platform_fallback,
        )
        if in_cooldown:
            continue
        return CashFallbackAdmission(
            status="eligible",
            model_name=cand,
            subject_id=subj,
            run_id=run_id,
        )

    return CashFallbackAdmission(
        status="no_credentials",
        model_name="",
        subject_id=subj,
        run_id=run_id,
        reason="no_cash_model_available",
    )


async def reserve_unattended_cash_fallback(
    *,
    subject_id: str,
    user_id: str,
    run_id: str | None,
    spent_credits: float = 0.0,
    policy: Any = None,
    model_pref: Mapping[str, Any] | None = None,
    selected_model: str | None = None,
    excluded_models: Sequence[str] | set[str] | frozenset[str] | None = None,
    port: Any = None,
    credential_check_fn: Any = None,
    cooldown_check_fn: Any = None,
    require_policy_fn: Any = None,
    conn: Any = None,
    allow_platform_fallback: bool = True,
    allow_byok: bool = True,
    model_config: Any = None,
) -> CashFallbackAdmission:
    """Select an available cash fallback model, check policy/cooldown/credentials, and reserve cash budget."""
    check = await check_unattended_cash_fallback_eligibility(
        subject_id=subject_id,
        user_id=user_id,
        run_id=run_id,
        policy=policy,
        model_pref=model_pref,
        selected_model=selected_model,
        excluded_models=excluded_models,
        credential_check_fn=credential_check_fn,
        cooldown_check_fn=cooldown_check_fn,
        require_policy_fn=require_policy_fn,
        allow_platform_fallback=allow_platform_fallback,
        allow_byok=allow_byok,
        model_config=model_config,
    )
    if check.status != "eligible" or not check.model_name:
        return check

    target_model = check.model_name
    subj = str(subject_id or user_id or "").strip()

    # Synchronous lease reservation under PostgreSQL advisory lock
    eff_port = port if port is not None else LOCAL_PORT
    acquire_kwargs: dict[str, Any] = {"is_unattended_fallback": True}
    if conn is not None:
        acquire_kwargs["conn"] = conn
    verdict = await eff_port.acquire(
        subj,
        str(run_id),
        float(spent_credits),
        1.0,
        False,
        **acquire_kwargs,
    )
    if verdict is None:
        return CashFallbackAdmission(
            status="error",
            model_name=target_model,
            subject_id=subj,
            run_id=run_id,
            reason="budget_acquire_unavailable",
        )
    if not verdict.granted:
        quota = verdict.quota if isinstance(verdict.quota, Mapping) else {}
        return CashFallbackAdmission(
            status="budget_exhausted",
            model_name=target_model,
            verdict=verdict,
            subject_id=subj,
            run_id=run_id,
            reason=str(quota.get("type") or "dalton_daily_budget"),
            message=str(quota.get("message") or ""),
        )

    return CashFallbackAdmission(
        status="admitted",
        model_name=target_model,
        verdict=verdict,
        subject_id=subj,
        run_id=run_id,
    )


def build_unattended_cash_fallback_record(
    *,
    original_model: str | None,
    provider: str | None = None,
    reason: str | None = None,
    notice_kind: str = "subscription_quota_exhausted",
    subject_id: str = "",
    execution_id: str | None = None,
    task_label: str | None = None,
    model_name: str | None = None,
) -> dict[str, Any]:
    """Build run metadata payload stored under ``subscription_fallback`` for cash fallback."""
    eff_model = str(model_name or "").strip()
    rec: dict[str, Any] = {
        "scope": "unattended_cash_fallback",
        "cash_fallback": True,
        "original_model": str(original_model or "当前订阅模型").strip(),
        "fallback_model": eff_model,
        "model_name": eff_model,
        "provider": provider,
        "reason": reason or notice_kind,
        "notice_kind": notice_kind,
        "subject_id": str(subject_id or "").strip(),
        "notice": format_cash_fallback_summary_line(
            charge_usd=None, model_name=eff_model
        ),
    }
    if execution_id:
        rec["execution_id"] = str(execution_id).strip()
    if task_label:
        rec["task_label"] = str(task_label).strip()
    return rec


async def _resolve_primary_admin_dm_target(admin_user_id: str, conn: Any) -> str | None:
    """Resolve the first deliverable bound proactive DM target (``<platform>:@me``) for ``admin_user_id``.

    Reuses the channel gateway's ``agent_messages.enabled`` and ``agent_messages.allowed``
    check (``is_proactive_target_allowed_in_settings``) so platforms that disallow proactive
    DMs are skipped before claiming ``dalton_channel_deliveries``.
    """
    from src.dalton.database.channel_gateway import is_proactive_target_allowed_in_settings
    from src.dalton.llm.model_prefs import load_bound_dm_targets
    from src.dalton.notify.failure_receipts import (
        _is_dm_target,
        normalize_channel_target,
    )

    bound = await load_bound_dm_targets(admin_user_id, conn=conn)
    bound_platforms = {
        item.split(":", 1)[0].strip().lower()
        for item in bound
        if isinstance(item, str) and ":" in item
    }
    if not bound_platforms:
        return None

    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT apps
            FROM dalton_channel_user_settings
            WHERE user_id = %s
            """,
            (admin_user_id,),
        )
        us_row = await cur.fetchone()
    apps_cfg = (us_row.get("apps") or {}) if isinstance(us_row, Mapping) else None

    preferred_candidates: list[str] = []
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT model_preference, other_preference
            FROM user_preferences
            WHERE user_id = %s
            """,
            (admin_user_id,),
        )
        pref_row = await cur.fetchone()
    if isinstance(pref_row, Mapping):
        for bag_key in ("model_preference", "other_preference"):
            bag = pref_row.get(bag_key)
            if isinstance(bag, Mapping) and isinstance(bag.get("dalton_notify_targets"), list):
                for item in bag["dalton_notify_targets"]:
                    s = str(item or "").strip()
                    if s:
                        preferred_candidates.append(s)
                break

    def _is_deliverable_dm(ch: str) -> bool:
        if ch not in bound_platforms:
            return False
        me_addr = f"{ch}:@me"
        if not is_channel_target_enabled(me_addr):
            return False
        allowed_ok, _ = is_proactive_target_allowed_in_settings(apps_cfg, ch, me_addr)
        return allowed_ok

    for raw in preferred_candidates:
        parsed = normalize_channel_target(raw)
        if parsed is None:
            continue
        ch, canon = parsed
        me_addr = f"{ch}:@me"
        if (canon == me_addr or _is_dm_target(canon)) and _is_deliverable_dm(ch):
            return me_addr

    for ch in sorted(bound_platforms):
        if _is_deliverable_dm(ch):
            return f"{ch}:@me"
    return None


async def maybe_send_daily_admin_cash_fallback_notice(
    *,
    subject_id: str,
    model_name: str | None = None,
    task_label: str | None = None,
    thread_id: str | None = None,
    run_id: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Send at most one DM per ``(budget_day, subject_id)`` to the primary admin.

    Deduplicates via ``dalton_channel_deliveries.delivery_key`` (primary key) using
    ``notice:ucash_daily:{budget_day}:{subject_id}``. Skips cleanly when
    ``CapabilityId.CHANNEL_GATEWAY`` is disabled.
    """
    if not has_capability(CapabilityId.CHANNEL_GATEWAY):
        return {"sent": False, "reason": "capability_disabled"}

    subj = str(subject_id or "").strip()
    if not subj:
        return {"sent": False, "reason": "missing_subject"}

    try:
        from src.dalton.access_tiers import get_primary_admin_user_id

        async def _prepare(db_conn: Any) -> dict[str, Any]:
            cfg = await resolve_user_budget_config(db_conn, subj)
            b_day, _, _, _ = _local_day_bounds(cfg["timezone"])
            cap_usd = cfg.get(
                "unattended_cash_daily_cap_usd",
                default_unattended_cash_daily_cap_usd(subj),
            )
            delivery_key = build_daily_admin_notice_delivery_key(
                b_day.isoformat(), subj
            )
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT status
                    FROM dalton_channel_deliveries
                    WHERE delivery_key = %s
                    """,
                    (delivery_key,),
                )
                existing = await cur.fetchone()
            if existing is not None:
                st = str(existing.get("status") or "").strip().lower()
                if st in ("in_flight", "sent", "partial", "unknown"):
                    return {
                        "skip": True,
                        "duplicate": True,
                        "delivery_key": delivery_key,
                    }

            admin_uid = str(
                (await get_primary_admin_user_id(conn=db_conn)) or ""
            ).strip()
            if not admin_uid:
                return {
                    "skip": True,
                    "reason": "no_primary_admin",
                    "delivery_key": delivery_key,
                }

            dm_target = await _resolve_primary_admin_dm_target(admin_uid, db_conn)
            if not dm_target:
                return {
                    "skip": True,
                    "reason": "no_dm_target",
                    "delivery_key": delivery_key,
                }

            return {
                "skip": False,
                "delivery_key": delivery_key,
                "admin_uid": admin_uid,
                "dm_target": dm_target,
                "cap_usd": cap_usd,
                "budget_day": b_day.isoformat(),
            }

        if conn is not None:
            prep = await _prepare(conn)
        else:
            async with get_db_connection() as db_conn:
                prep = await _prepare(db_conn)

        if prep.get("skip"):
            out = {"sent": False, "delivery_key": prep.get("delivery_key")}
            if prep.get("duplicate"):
                out["duplicate"] = True
            if prep.get("reason"):
                out["reason"] = prep["reason"]
            return out

        gateway_url = (get_dalton_channel_gateway_url() or "").strip().rstrip("/")
        service_token = (get_internal_service_token() or "").strip()
        if not gateway_url or not service_token:
            return {
                "sent": False,
                "reason": "gateway_unconfigured",
                "delivery_key": prep["delivery_key"],
            }

        notice_text = format_daily_admin_cash_fallback_notice(
            subject_id=subj,
            cap_usd=prep["cap_usd"],
            model_name=model_name,
            task_label=task_label,
        )
        # Send via the existing explicit-target proactive DM path (`POST /agent/send`
        # with `target="<platform>:@me"` and no source thread/run binding) so company
        # or cross-user tasks still authorize cleanly against the primary admin's DM.
        payload = {
            "thread_id": None,
            "run_id": None,
            "tool_call_id": None,
            "idempotency_key": prep["delivery_key"],
            "turn_platform": None,
            "workspace_id": None,
            "target": prep["dm_target"],
            "text": notice_text,
            "files": [],
            "reply": False,
            "new_thread": False,
        }
        headers = {
            "X-Service-Token": service_token,
            "X-User-Id": prep["admin_uid"],
            "Content-Type": "application/json",
        }
        url = f"{gateway_url}/agent/send"
        if http_client is not None:
            resp = await http_client.post(
                url, json=payload, headers=headers, timeout=_DAILY_NOTICE_TIMEOUT_S
            )
        else:
            async with httpx.AsyncClient(
                follow_redirects=False, trust_env=False
            ) as client:
                resp = await client.post(
                    url, json=payload, headers=headers, timeout=_DAILY_NOTICE_TIMEOUT_S
                )

        body: Mapping[str, Any] = {}
        try:
            parsed = resp.json()
            if isinstance(parsed, Mapping):
                body = parsed
        except Exception:
            body = {}
        status_str = str(body.get("status") or "").strip().lower()
        is_dup = bool(body.get("duplicate"))
        sent_ok = resp.status_code < 300 and status_str in ("sent", "partial") and not is_dup
        return {
            "sent": sent_ok,
            "duplicate": is_dup,
            "status_code": resp.status_code,
            "status": status_str or None,
            "delivery_key": prep["delivery_key"],
            "target": prep["dm_target"],
            "text": notice_text,
        }
    except Exception as exc:
        logger.warning(
            "[UNATTENDED_CASH_FALLBACK] Failed sending daily admin notice for subject=%s: %s",
            subj,
            exc,
        )
        return {"sent": False, "reason": "send_error"}
