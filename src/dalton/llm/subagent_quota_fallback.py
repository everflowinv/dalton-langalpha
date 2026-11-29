"""Pre-dispatch quota-cooldown fallback for background subagents.

When a subagent's default model is in an active Redis quota/balance exhaustion
cooldown (``out_of_credit``, ``quota_exceeded``, ``plan_limit`` — never ordinary
``rate_limited`` throttling or subscription entitlement ``plan_excludes``), walk
the configured fallback chain (respecting ``TaskModelGate`` / team model catalog /
policy / credentials) and pick the first usable candidate that is not itself in
cooldown. Never silently retry the cooled-down model; when no usable fallback
exists (including an empty fallback list), return a clear error describing both
the cooldown and the absence/exhaustion of fallback models.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import structlog

from ptc_agent.config.agent import TaskAsk, TaskModel, TaskModelRefused
from src.dalton.workflows.modeling_probe import classify_workflow_error
from src.llms.model_identity import api_model_id, catalog_model

logger = structlog.get_logger(__name__)

# Structured Redis refusal reasons that represent explicit quota / balance
# exhaustion and therefore qualify for pre-dispatch model fallback. Ordinary
# ``rate_limited`` throttling and subscription entitlement ``plan_excludes``
# are intentionally excluded.
QUOTA_FALLBACK_REASONS: frozenset[str] = frozenset(
    {
        "out_of_credit",
        "quota_exceeded",
        "plan_limit",
    }
)


def is_quota_fallback_eligible(
    reason: str | None,
    quota_msg: str | None = None,
) -> bool:
    """Return True iff the cooldown represents explicit quota/balance exhaustion."""
    if isinstance(reason, str) and reason.strip():
        return reason.strip().lower() in QUOTA_FALLBACK_REASONS
    text = str(quota_msg or "").strip()
    if not text:
        return False
    low = text.lower()
    if (
        "请求频率限制" in text
        or "rate_limited" in low
        or "rate limit" in low
        or "plan_excludes" in low
        or "不在当前订阅" in text
    ):
        return False
    return classify_workflow_error(None, text) == "quota_exhausted"


def _client_model_name(client: Any, fallback_name: str = "") -> str:
    if fallback_name:
        return fallback_name
    if client is None:
        return ""
    meta = getattr(client, "metadata", None)
    if isinstance(meta, dict):
        mm = meta.get("manifest_model")
        if isinstance(mm, str) and mm.strip():
            return mm.strip()
    return catalog_model(client) or api_model_id(client) or ""


def _candidate_names_and_clients(
    mw: Any,
    failed_model_name: str,
) -> tuple[list[str], dict[str, Any]]:
    """Collect ordered deduplicated fallback names and any pre-resolved clients."""
    raw_names: Sequence[str] = getattr(mw, "fallback_models", None) or ()
    raw_pairs: Sequence[tuple[str, Any]] = getattr(mw, "fallback_clients", None) or ()

    clients_by_name: dict[str, Any] = {}
    ordered_names: list[str] = []
    seen: set[str] = {failed_model_name} if failed_model_name else set()

    for name, client in raw_pairs:
        if isinstance(name, str) and name.strip() and client is not None:
            clean = name.strip()
            clients_by_name.setdefault(clean, client)

    for name in raw_names:
        if not isinstance(name, str):
            continue
        clean = name.strip()
        if clean and clean not in seen:
            seen.add(clean)
            ordered_names.append(clean)

    for name, client in raw_pairs:
        if not isinstance(name, str) or client is None:
            continue
        clean = name.strip()
        if clean and clean not in seen:
            seen.add(clean)
            ordered_names.append(clean)

    return ordered_names, clients_by_name


async def resolve_subscription_pool_fallback(
    mw: Any,
    subagent_type: str,
    *,
    failed_client: Any = None,
    failed_model_name: str = "",
    quota_msg: str = "",
    user_id: str | None = None,
    excluded_models: Sequence[str] | None = None,
    preferred_order: Sequence[str] | None = None,
    allowed_pool: Sequence[str] | None = None,
    availability_fn: Any = None,
    acquire_fn: Any = None,
) -> tuple[TaskModel | None, str]:
    """Select the next usable model from the authorized ``$0`` subscription pool.

    Reuses lane 104's ``unattended_fallback`` pool resolution and structured cooldown
    probing (``resolve_unattended_fallback_chain``, ``inspect_subscription_availability``,
    and ``acquire_fallback_candidate_live``). Every candidate MUST belong to the resolved
    ``$0`` subscription pool and pass the same admission gate (paid models are never chosen).
    """
    from ptc_agent.agent.middleware.model_resilience import check_oauth_quota_cooldown
    from src.dalton.llm.unattended_fallback import (
        acquire_fallback_candidate_live,
        inspect_subscription_availability,
        resolve_unattended_fallback_chain,
    )

    failed_name = _client_model_name(failed_client, failed_model_name)
    excluded = {str(m).strip() for m in (excluded_models or ()) if str(m).strip()}
    if failed_name:
        excluded.add(failed_name)

    skip_keys: list[str] = []
    _avail_probe = availability_fn or inspect_subscription_availability
    if user_id and failed_name:
        try:
            primary_avail = await _avail_probe(
                str(user_id),
                failed_name,
                client=failed_client,
                ignore_custom_models=True,
                include_any_cooldown=True,
            )
            if primary_avail.cooldown_key:
                skip_keys.append(primary_avail.cooldown_key)
        except Exception:
            pass

    pool_candidates = resolve_unattended_fallback_chain(
        primary_model=failed_name or None,
        allowed_pool=allowed_pool,
        skip_cooldown_keys=skip_keys,
        user_id=user_id,
    )
    pool_candidates = [c for c in pool_candidates if c not in excluded]
    pool_whitelist: set[str] = set(pool_candidates)
    if allowed_pool is not None:
        pool_whitelist.update(str(m).strip() for m in allowed_pool if str(m).strip())
    if preferred_order:
        pool_set = set(pool_candidates)
        ordered: list[str] = []
        for pref in preferred_order:
            clean = str(pref or "").strip()
            if clean in pool_set and clean not in ordered:
                ordered.append(clean)
        for cand in pool_candidates:
            if cand not in ordered:
                ordered.append(cand)
        pool_candidates = ordered
    if not pool_candidates:
        return None, f"{quota_msg}（已授权 $0 订阅池无其他可用模型）" if quota_msg else "已授权 $0 订阅池无其他可用模型"

    _, clients_by_name = _candidate_names_and_clients(mw, failed_name)
    task_models = getattr(mw, "task_models", None)
    _acquire = acquire_fn or acquire_fallback_candidate_live
    tried_details: list[str] = []

    def _is_custom_shadowed(model_key: str) -> bool:
        if task_models is None:
            return False
        pref = getattr(task_models, "_model_pref", None)
        if not isinstance(pref, dict) or not pref:
            return False
        try:
            from src.server.services.llm import user_models

            if user_models.custom_model(pref, model_key) is not None:
                return True
        except Exception:
            pass
        return False

    def _client_is_paid_or_custom(client: Any) -> bool:
        if client is None:
            return False
        meta = getattr(client, "metadata", None)
        if isinstance(meta, dict):
            if meta.get("is_custom") or meta.get("custom_model") or meta.get("custom_provider"):
                return True
            b_val = str(meta.get("billing") or "").strip().lower()
            if b_val and b_val not in ("oauth", "subscription"):
                return True
        return False

    from src.dalton.llm.unattended_fallback import is_verified_system_subscription_model

    for cand_name in pool_candidates:
        if _is_custom_shadowed(cand_name):
            tried_details.append(f"{cand_name}(被同名自定义模型覆盖)")
            continue

        admission: Any = None
        if user_id or acquire_fn is not None:
            try:
                admission = await _acquire(
                    subject_user_id=str(user_id or ""),
                    candidate_model=cand_name,
                    allowed_pool=allowed_pool,
                    availability_fn=availability_fn,
                )
                if not admission.admitted:
                    tried_details.append(f"{cand_name}({admission.reason or '未通过准入'})")
                    continue
                if getattr(admission, "billing", "oauth") not in ("oauth", "subscription"):
                    tried_details.append(f"{cand_name}(非 $0 订阅计费路由)")
                    continue
            except Exception as exc:
                logger.warning(
                    "[SubagentQuotaFallback] Subscription pool admission check failed; skipping",
                    subagent_type=subagent_type,
                    candidate=cand_name,
                    error=str(exc),
                )
                tried_details.append(f"{cand_name}(准入检查异常)")
                continue

        picked: TaskModel | None = None
        if task_models is not None and callable(getattr(task_models, "resolve", None)):
            try:
                resolved = await task_models.resolve(
                    TaskAsk(model=cand_name), subagent_type
                )
            except Exception as exc:
                logger.warning(
                    "[SubagentQuotaFallback] Subscription pool candidate resolution raised; skipping",
                    subagent_type=subagent_type,
                    candidate=cand_name,
                    error=str(exc),
                )
                tried_details.append(f"{cand_name}(解析异常)")
                continue
            if resolved is None:
                tried_details.append(f"{cand_name}(与原模型相同)")
                continue
            if isinstance(resolved, TaskModelRefused):
                reason = getattr(resolved, "reason", None) or "不可用"
                tried_details.append(f"{cand_name}({reason})")
                continue
            picked = resolved
        else:
            cand_client = clients_by_name.get(cand_name)
            if cand_client is None:
                tried_details.append(f"{cand_name}(无可用客户端)")
                continue
            picked = TaskModel(
                name=cand_name,
                display_name=cand_name,
                client=cand_client,
                guidance=None,
                model=None,
            )

        # Codex R2 #8 fix: bind $0 admission strictly to the FINAL resolved model,
        # credentials, and billing route (reject custom shadows & out-of-pool effort variants).
        final_name = str(picked.name or "").strip()
        if not final_name or final_name in excluded:
            tried_details.append(f"{cand_name}(最终映射模型无效或已排除)")
            continue
        if _is_custom_shadowed(final_name) or _client_is_paid_or_custom(picked.client):
            tried_details.append(f"{final_name}(命中自定义或付费计费路由)")
            continue
        if final_name not in pool_whitelist or not is_verified_system_subscription_model(final_name):
            tried_details.append(f"{cand_name}->{final_name}(不在 $0 订阅白名单内)")
            continue
        client_cat = catalog_model(picked.client) if picked.client is not None else ""
        if client_cat and client_cat != final_name:
            if (
                client_cat not in pool_whitelist
                or _is_custom_shadowed(client_cat)
                or not is_verified_system_subscription_model(client_cat)
            ):
                tried_details.append(f"{final_name}/{client_cat}(客户端实际模型不在 $0 白名单内)")
                continue
        if final_name != cand_name and (user_id or acquire_fn is not None):
            try:
                final_adm = await _acquire(
                    subject_user_id=str(user_id or ""),
                    candidate_model=final_name,
                    allowed_pool=allowed_pool,
                    availability_fn=availability_fn,
                )
                if not final_adm.admitted or getattr(final_adm, "billing", "oauth") not in ("oauth", "subscription"):
                    tried_details.append(f"{final_name}(最终变体未通过 $0 准入)")
                    continue
            except Exception:
                tried_details.append(f"{final_name}(最终变体准入异常)")
                continue

        cand_cooldown = await check_oauth_quota_cooldown(
            picked.client,
            model_name=final_name,
            user_id=user_id,
        )
        if cand_cooldown:
            tried_details.append(f"{final_name}(额度冷却中)")
            continue

        logger.warning(
            "[SubagentQuotaFallback] Switching subagent to $0 subscription pool model",
            subagent_type=subagent_type,
            from_model=failed_name or "default",
            to_model=final_name,
        )
        return picked, ""

    detail_str = "、".join(tried_details[:6])
    suffix = (
        f"（已尝试 $0 订阅池 {detail_str}，均不可用或处于额度冷却）"
        if detail_str
        else "（已授权 $0 订阅池无可用模型）"
    )
    return None, f"{quota_msg}{suffix}" if quota_msg else suffix.strip("（）")


async def resolve_subagent_quota_fallback(
    mw: Any,
    subagent_type: str,
    *,
    failed_client: Any,
    failed_model_name: str,
    quota_msg: str,
    cooldown_reason: str | None = None,
    user_id: str | None = None,
    include_subscription_pool: bool = True,
    subscription_pool_only: bool = False,
    allowed_pool: Sequence[str] | None = None,
    availability_fn: Any = None,
    acquire_fn: Any = None,
) -> tuple[TaskModel | None, str]:
    """Find the first non-cooled-down fallback ``TaskModel`` for a subagent dispatch.

    When ``subscription_pool_only=True`` (always enforced for workflow subagents),
    EVERY candidate — including entries from ``mw.fallback_models`` — must pass
    the authorized ``$0`` subscription pool membership and live admission check
    so paid models are never selected.

    Returns ``(fallback_task_model, "")`` on success, or ``(None, error_message)``
    when the cooldown is not eligible for fallback or no usable fallback is available.
    """
    from ptc_agent.agent.middleware.model_resilience import check_oauth_quota_cooldown

    if not is_quota_fallback_eligible(cooldown_reason, quota_msg):
        return None, quota_msg

    failed_name = _client_model_name(failed_client, failed_model_name)
    candidates, clients_by_name = _candidate_names_and_clients(mw, failed_name)

    if subscription_pool_only:
        return await resolve_subscription_pool_fallback(
            mw,
            subagent_type,
            failed_client=failed_client,
            failed_model_name=failed_name,
            quota_msg=quota_msg,
            user_id=user_id,
            preferred_order=candidates,
            allowed_pool=allowed_pool,
            availability_fn=availability_fn,
            acquire_fn=acquire_fn,
        )

    task_models = getattr(mw, "task_models", None)
    tried_details: list[str] = []

    for cand_name in candidates:
        picked: TaskModel | None = None
        if task_models is not None and callable(getattr(task_models, "resolve", None)):
            try:
                resolved = await task_models.resolve(
                    TaskAsk(model=cand_name), subagent_type
                )
            except Exception as exc:
                logger.warning(
                    "[SubagentQuotaFallback] Candidate resolution raised; skipping",
                    subagent_type=subagent_type,
                    candidate=cand_name,
                    error=str(exc),
                )
                tried_details.append(f"{cand_name}(解析异常)")
                continue
            if resolved is None:
                # Candidate resolved to the subagent's own (already cooled-down) model.
                tried_details.append(f"{cand_name}(与原模型相同)")
                continue
            if isinstance(resolved, TaskModelRefused):
                reason = getattr(resolved, "reason", None) or "不可用"
                tried_details.append(f"{cand_name}({reason})")
                continue
            picked = resolved
        else:
            cand_client = clients_by_name.get(cand_name)
            if cand_client is None:
                tried_details.append(f"{cand_name}(无可用客户端)")
                continue
            picked = TaskModel(
                name=cand_name,
                display_name=cand_name,
                client=cand_client,
                guidance=None,
                model=None,
            )

        cand_cooldown = await check_oauth_quota_cooldown(
            picked.client,
            model_name=picked.name,
            user_id=user_id,
        )
        if cand_cooldown:
            tried_details.append(f"{picked.name}(额度冷却中)")
            continue

        logger.warning(
            "[SubagentQuotaFallback] Switching subagent dispatch away from cooled-down model",
            subagent_type=subagent_type,
            from_model=failed_name or "default",
            to_model=picked.name,
            cooldown_reason=quota_msg[:200],
        )
        return picked, ""

    # Fall back to the authorized $0 subscription pool (lane 104) when the
    # configured fallback list is empty or exhausted.
    if include_subscription_pool:
        pool_tm, pool_err = await resolve_subscription_pool_fallback(
            mw,
            subagent_type,
            failed_client=failed_client,
            failed_model_name=failed_name,
            quota_msg=quota_msg,
            user_id=user_id,
            excluded_models=candidates,
        )
        if pool_tm is not None:
            return pool_tm, ""
        if not candidates and pool_err:
            return None, pool_err

    if not candidates:
        return None, f"{quota_msg}（当前无可用回退模型）"

    detail_str = "、".join(tried_details[:6])
    suffix = (
        f"（已按回退链尝试 {detail_str}，均不可用或处于额度冷却）"
        if detail_str
        else "（当前未配置可用回退模型）"
    )
    return None, f"{quota_msg}{suffix}"
