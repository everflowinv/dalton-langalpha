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
from src.dalton.llm.unattended_fallback import QUOTA_OR_AUTH_REASONS
from src.dalton.workflows.modeling_probe import classify_workflow_error
from src.llms.model_identity import api_model_id, catalog_model

logger = structlog.get_logger(__name__)

# Structured Redis refusal reasons that represent explicit quota / balance
# exhaustion and therefore qualify for pre-dispatch model fallback. Ordinary
# ``rate_limited`` throttling and subscription entitlement ``plan_excludes``
# are intentionally excluded unless unattended cash fallback is explicitly
# enabled on a confirmed unattended turn.
QUOTA_FALLBACK_REASONS: frozenset[str] = frozenset(
    {
        "out_of_credit",
        "quota_exceeded",
        "plan_limit",
    }
)


def _is_unattended_cash_active(unattended_turn: bool = False) -> bool:
    """Return True iff the cash fallback switch is ON and the turn is confirmed unattended."""
    from ptc_agent.agent.middleware.credit_gate import current_credit_gate
    from src.dalton.settings import is_unattended_cash_fallback_enabled

    if not is_unattended_cash_fallback_enabled():
        return False
    if unattended_turn:
        return True
    gate = current_credit_gate.get()
    return bool(gate is not None and getattr(gate.lease, "is_unattended_fallback", False))


def is_quota_fallback_eligible(
    reason: str | None,
    quota_msg: str | None = None,
    *,
    unattended_turn: bool = False,
) -> bool:
    """Return True iff the cooldown qualifies for pre-dispatch subagent fallback."""
    extended_unattended = _is_unattended_cash_active(unattended_turn)
    allowed_reasons = QUOTA_OR_AUTH_REASONS if extended_unattended else QUOTA_FALLBACK_REASONS
    if isinstance(reason, str) and reason.strip():
        return reason.strip().lower() in allowed_reasons
    text = str(quota_msg or "").strip()
    if not text:
        return False
    low = text.lower()
    if (
        "请求频率限制" in text
        or "rate_limited" in low
        or "rate limit" in low
    ):
        return False
    if not extended_unattended and (
        "plan_excludes" in low or "不在当前订阅" in text
    ):
        return False
    if extended_unattended and (
        "plan_excludes" in low
        or "不在当前订阅" in text
        or "invalid_key" in low
    ):
        return True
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


async def _release_failed_subagent_cash_reservation(
    port: Any,
    subject_id: str,
    run_id: str,
    generation: int | None,
    *,
    clear_unattended_fallback: bool,
) -> None:
    """Release a subagent cash fallback reservation when model resolution fails or is refused."""
    from src.dalton.budget.port import LOCAL_PORT

    eff_port = port if port is not None else LOCAL_PORT
    release_fn = getattr(eff_port, "release", None)
    if not callable(release_fn):
        return
    try:
        await release_fn(
            subject_id,
            run_id,
            generation,
            clear_unattended_fallback=clear_unattended_fallback,
        )
    except Exception as exc:
        logger.warning(
            "[SubagentQuotaFallback] Failed releasing unused cash fallback reservation",
            subject_id=subject_id,
            run_id=run_id,
            generation=generation,
            error=str(exc),
        )


async def _try_subagent_cash_fallback(
    mw: Any,
    subagent_type: str,
    *,
    user_id: str | None,
    unattended_turn: bool,
    quota_msg: str,
    run_id: str | None = None,
    subject_id: str | None = None,
    port: Any = None,
    credential_check_fn: Any = None,
) -> tuple[TaskModel | None, str | None]:
    """Attempt cash fallback to the turn's selected (or first available) pay-as-you-go API model.

    Returns ``(TaskModel, None)`` on success, ``(None, budget_exhausted_msg)`` when
    the daily cash cap rejects the switch, or ``(None, None)`` when cash fallback is
    not applicable / no cash model is available (so the caller keeps the original error).
    """
    from collections.abc import Mapping

    from ptc_agent.agent.middleware.credit_gate import current_credit_gate
    from src.dalton.llm.unattended_cash_fallback import (
        maybe_send_daily_admin_cash_fallback_notice,
        reserve_unattended_cash_fallback,
    )

    if not _is_unattended_cash_active(unattended_turn):
        return None, None

    gate = current_credit_gate.get()
    was_already_unattended = bool(
        gate is not None and getattr(gate.lease, "is_unattended_fallback", False)
    )

    eff_run_id = (
        str(run_id or "").strip()
        or (str(gate.lease.run_ref) if gate is not None else "")
    )
    eff_subject = (
        str(subject_id or "").strip()
        or (str(gate.lease.recorded_as) if gate is not None else "")
        or str(user_id or "").strip()
    )
    eff_user = str(user_id or eff_subject).strip()
    if not eff_run_id or not eff_subject:
        return None, None

    task_models = getattr(mw, "task_models", None)
    allow_platform_fallback = True
    allow_byok = True
    tm_policy: Any = None
    tm_model_pref: Mapping[str, Any] | None = None
    parent_cash_model = ""
    if gate is not None:
        parent_cash_model = str(
            getattr(gate.lease, "unattended_fallback_model", "") or ""
        ).strip()
    if task_models is not None:
        tm_config = getattr(task_models, "_config", None)
        if tm_config is not None:
            from src.server.services.llm.clients import is_own_key_turn

            allow_platform_fallback = not is_own_key_turn(tm_config)
            if not parent_cash_model:
                ucash_meta = getattr(tm_config, "_dalton_unattended_cash_fallback", None)
                if isinstance(ucash_meta, Mapping):
                    parent_cash_model = str(ucash_meta.get("model_name") or "").strip()
        raw_pref = getattr(task_models, "_model_pref", None)
        if isinstance(raw_pref, Mapping):
            tm_model_pref = raw_pref
        tm_is_byok = getattr(task_models, "_is_byok", None)
        raw_policy = getattr(task_models, "_policy", None)
        if raw_policy is not None:
            from src.server.services.policy import Policy

            if isinstance(raw_policy, Policy):
                tm_policy = raw_policy
        if isinstance(tm_is_byok, bool):
            allow_byok = (
                bool(tm_policy.byok(tm_is_byok))
                if tm_policy is not None
                else tm_is_byok
            )
    if not allow_platform_fallback and not allow_byok:
        return None, None

    spent_credits = float(gate.lease.spend()) if gate is not None else 0.0
    admission = await reserve_unattended_cash_fallback(
        subject_id=eff_subject,
        user_id=eff_user,
        run_id=eff_run_id,
        spent_credits=spent_credits,
        policy=tm_policy,
        model_pref=tm_model_pref,
        selected_model=parent_cash_model or None,
        port=port,
        credential_check_fn=credential_check_fn,
        allow_platform_fallback=allow_platform_fallback,
        allow_byok=allow_byok,
    )
    if admission.status == "budget_exhausted":
        msg = admission.message or f"{quota_msg}（无人值守现金保底每日上限已用完）"
        return None, msg
    if not admission.admitted or admission.verdict is None or not admission.model_name:
        return None, None

    cash_model = admission.model_name
    picked: TaskModel | None = None
    if task_models is not None and callable(getattr(task_models, "resolve", None)):
        try:
            resolved = await task_models.resolve(
                TaskAsk(model=cash_model), subagent_type
            )
            if resolved is not None and not isinstance(resolved, TaskModelRefused):
                picked = resolved
        except Exception as exc:
            logger.warning(
                "[SubagentQuotaFallback] Cash fallback model resolution raised",
                subagent_type=subagent_type,
                model=cash_model,
                error=str(exc),
            )
            if not was_already_unattended:
                await _release_failed_subagent_cash_reservation(
                    port,
                    eff_subject,
                    eff_run_id,
                    admission.verdict.generation,
                    clear_unattended_fallback=True,
                )
            elif gate is not None:
                gate.lease._record(admission.verdict)
            return None, None
    else:
        _, clients_by_name = _candidate_names_and_clients(mw, "")
        cand_client = clients_by_name.get(cash_model)
        if cand_client is not None:
            picked = TaskModel(
                name=cash_model,
                display_name=cash_model,
                client=cand_client,
                guidance=None,
                model=None,
            )

    if picked is None:
        if not was_already_unattended:
            await _release_failed_subagent_cash_reservation(
                port,
                eff_subject,
                eff_run_id,
                admission.verdict.generation,
                clear_unattended_fallback=True,
            )
        elif gate is not None:
            gate.lease._record(admission.verdict)
        return None, None

    if gate is not None:
        chosen_cash_model = picked.name or cash_model
        await gate.lease.activate_unattended_fallback(
            admission.verdict, model_name=chosen_cash_model
        )

    try:
        await maybe_send_daily_admin_cash_fallback_notice(
            subject_id=eff_subject,
            model_name=picked.name or cash_model,
            run_id=eff_run_id,
        )
    except Exception:
        pass

    logger.warning(
        "[SubagentQuotaFallback] Switching unattended subagent to cash fallback model",
        subagent_type=subagent_type,
        to_model=picked.name,
        subject_id=eff_subject,
    )
    return picked, None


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
    unattended_turn: bool = False,
    run_id: str | None = None,
    subject_id: str | None = None,
    budget_port: Any = None,
    cash_credential_check_fn: Any = None,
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
    primary_avail_kind: str | None = None
    use_capacity_cooldown = bool(unattended_turn)
    _avail_probe = availability_fn or inspect_subscription_availability
    if user_id and failed_name:
        try:
            primary_avail = await _avail_probe(
                str(user_id),
                failed_name,
                client=failed_client,
                ignore_custom_models=True,
                include_any_cooldown=True,
                **({"include_capacity_cooldown": True} if use_capacity_cooldown else {}),
            )
            primary_avail_kind = getattr(primary_avail, "kind", None)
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
        if primary_avail_kind != "capacity_unavailable":
            cash_tm, cash_err = await _try_subagent_cash_fallback(
                mw,
                subagent_type,
                user_id=user_id,
                unattended_turn=unattended_turn,
                quota_msg=quota_msg,
                run_id=run_id,
                subject_id=subject_id,
                port=budget_port,
                credential_check_fn=cash_credential_check_fn,
            )
            if cash_tm is not None:
                return cash_tm, ""
            if cash_err:
                return None, cash_err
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

    def _verify_client_zero_dollar_route(
        picked_tm: TaskModel,
    ) -> tuple[bool, str]:
        """Strictly verify the FINAL resolved TaskModel & client against real factory fields.

        Real factory metadata (``src/llms/llm.py:969,1095`` & ``task_model.py:381``):
        - ``TaskModel.is_custom_model`` and ``client.metadata["is_custom_model"]``
        - ``client.metadata["billing_type"]`` (MUST equal ``"oauth"``; fail closed if missing!)
        - ``client.metadata["manifest_model"]`` (MUST be in ``$0`` whitelist & system subscription catalog)
        - ``client.metadata["provider_route"]`` (must not point to an off-manifest custom endpoint)
        """
        from src.dalton.llm.unattended_fallback import is_verified_system_subscription_model
        from src.llms.llm import ROUTE_ENDPOINT_SEP
        from src.llms.model_identity import client_is_custom_model

        client = getattr(picked_tm, "client", None)
        if client is None:
            return False, "缺少客户端对象"
        if bool(getattr(picked_tm, "is_custom_model", False)):
            return False, "命中用户自定义模型(TaskModel.is_custom_model)"
        if client_is_custom_model(client) is True:
            return False, "命中用户自定义模型(client.metadata.is_custom_model)"
        meta = getattr(client, "metadata", None)
        if not isinstance(meta, dict):
            return False, "客户端缺少计费路由元数据"
        if meta.get("is_custom_model") or meta.get("custom_model") or meta.get("custom_provider"):
            return False, "命中自定义模型或自定义供应商"
        b_type = str(meta.get("billing_type") or "").strip().lower()
        if b_type != "oauth":
            return False, f"客户端计费路由非 OAuth 订阅({b_type or 'missing_billing_type'})"
        prov_route = str(meta.get("provider_route") or "").strip()
        if prov_route and ROUTE_ENDPOINT_SEP in prov_route:
            return False, f"客户端指向非目录端点({prov_route})"
        manifest_m = str(meta.get("manifest_model") or "").strip()
        if not manifest_m:
            return False, "客户端缺少目录模型标识(manifest_model)"
        if (
            manifest_m not in pool_whitelist
            or _is_custom_shadowed(manifest_m)
            or not is_verified_system_subscription_model(manifest_m)
        ):
            return False, f"客户端目录模型 {manifest_m} 不在 $0 系统订阅白名单内"
        client_cat = catalog_model(client)
        if client_cat:
            if (
                client_cat not in pool_whitelist
                or _is_custom_shadowed(client_cat)
                or not is_verified_system_subscription_model(client_cat)
            ):
                return False, f"客户端实际模型 {client_cat} 不在 $0 订阅白名单内"
        return True, ""

    from src.dalton.llm.unattended_fallback import is_verified_system_subscription_model

    deferred_capacity_picks: list[tuple[TaskModel, str]] = []

    for cand_name in pool_candidates:
        if _is_custom_shadowed(cand_name):
            tried_details.append(f"{cand_name}(被同名自定义模型覆盖)")
            continue

        # Step 1: Resolve the EXACT TaskModel + client object FIRST so admission & dispatch
        # always operate on the exact same client instance.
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

        # Step 2: Verify the exact resolved TaskModel & client's real factory billing_type,
        # is_custom_model, manifest_model, and catalog identity (fail closed on missing fields).
        final_name = str(picked.name or "").strip()
        if not final_name or final_name in excluded:
            tried_details.append(f"{cand_name}(最终映射模型无效或已排除)")
            continue
        if _is_custom_shadowed(final_name):
            tried_details.append(f"{final_name}(被同名自定义模型覆盖)")
            continue
        if final_name not in pool_whitelist or not is_verified_system_subscription_model(final_name):
            tried_details.append(f"{cand_name}->{final_name}(不在 $0 订阅白名单内)")
            continue
        client_ok, client_reason = _verify_client_zero_dollar_route(picked)
        if not client_ok:
            tried_details.append(f"{final_name}({client_reason})")
            continue

        # Step 3: Live admission bound to THIS exact resolved client object & final model name.
        cand_capacity_cooled = False
        if user_id or acquire_fn is not None:
            _base_avail = availability_fn or inspect_subscription_availability

            async def _client_bound_avail(
                subj_uid: str,
                m_name: str,
                *args: Any,
                _bound_client: Any = picked.client,
                **kwargs: Any,
            ) -> Any:
                kwargs["client"] = _bound_client
                if use_capacity_cooldown:
                    kwargs.setdefault("include_capacity_cooldown", True)
                return await _base_avail(subj_uid, m_name, *args, **kwargs)

            try:
                admission = await _acquire(
                    subject_user_id=str(user_id or ""),
                    candidate_model=final_name,
                    allowed_pool=allowed_pool,
                    availability_fn=_client_bound_avail,
                    **(
                        {"include_capacity_cooldown": True}
                        if (use_capacity_cooldown and acquire_fn is None)
                        else {}
                    ),
                )
                if not admission.admitted:
                    tried_details.append(f"{final_name}({admission.reason or '未通过准入'})")
                    continue
                cand_capacity_cooled = bool(getattr(admission, "capacity_cooled", False))
                if getattr(admission, "billing", None) not in ("oauth", "subscription"):
                    tried_details.append(f"{final_name}(非 $0 订阅计费路由)")
                    continue
                adm_route = getattr(admission, "route", None)
                if adm_route is not None:
                    r_bill = str(getattr(adm_route, "billing", "") or "").strip().lower()
                    if r_bill and r_bill not in ("oauth", "subscription"):
                        tried_details.append(f"{final_name}(准入路由非 OAuth 订阅:{r_bill})")
                        continue
                    r_prov = str(getattr(adm_route, "provider", "") or "").strip().lower()
                    c_prov = str((getattr(picked.client, "metadata", None) or {}).get("pricing_provider") or "").strip().lower()
                    if r_prov and c_prov and r_prov != c_prov:
                        tried_details.append(f"{final_name}(客户端供应商 {c_prov} 与准入路由 {r_prov} 不一致)")
                        continue
            except Exception as exc:
                logger.warning(
                    "[SubagentQuotaFallback] Subscription pool admission check failed; skipping",
                    subagent_type=subagent_type,
                    candidate=final_name,
                    error=str(exc),
                )
                tried_details.append(f"{final_name}(准入检查异常)")
                continue

        # Step 4: Verify live cooldown on THIS exact same client object.
        cand_cooldown = await check_oauth_quota_cooldown(
            picked.client,
            model_name=final_name,
            user_id=user_id,
        )
        if cand_cooldown:
            tried_details.append(f"{final_name}(额度冷却中)")
            continue

        if use_capacity_cooldown and cand_capacity_cooled:
            deferred_capacity_picks.append((picked, final_name))
            continue

        logger.warning(
            "[SubagentQuotaFallback] Switching subagent to $0 subscription pool model",
            subagent_type=subagent_type,
            from_model=failed_name or "default",
            to_model=final_name,
        )
        return picked, ""

    if deferred_capacity_picks:
        deferred_picked, deferred_name = deferred_capacity_picks[0]
        logger.warning(
            "[SubagentQuotaFallback] Switching subagent to capacity-cooled $0 subscription backup (no healthy candidate)",
            subagent_type=subagent_type,
            from_model=failed_name or "default",
            to_model=deferred_name,
        )
        return deferred_picked, ""

    if primary_avail_kind != "capacity_unavailable":
        cash_tm, cash_err = await _try_subagent_cash_fallback(
            mw,
            subagent_type,
            user_id=user_id,
            unattended_turn=unattended_turn,
            quota_msg=quota_msg,
            run_id=run_id,
            subject_id=subject_id,
            port=budget_port,
            credential_check_fn=cash_credential_check_fn,
        )
        if cash_tm is not None:
            return cash_tm, ""
        if cash_err:
            return None, cash_err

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
    unattended_turn: bool = False,
    run_id: str | None = None,
    subject_id: str | None = None,
    budget_port: Any = None,
    cash_credential_check_fn: Any = None,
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

    unattended_cash_active = _is_unattended_cash_active(unattended_turn)
    if not is_quota_fallback_eligible(
        cooldown_reason,
        quota_msg,
        unattended_turn=unattended_turn,
    ):
        return None, quota_msg

    failed_name = _client_model_name(failed_client, failed_model_name)
    candidates, clients_by_name = _candidate_names_and_clients(mw, failed_name)

    if subscription_pool_only or unattended_cash_active:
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
            unattended_turn=unattended_turn,
            run_id=run_id,
            subject_id=subject_id,
            budget_port=budget_port,
            cash_credential_check_fn=cash_credential_check_fn,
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
            unattended_turn=unattended_turn,
            run_id=run_id,
            subject_id=subject_id,
            budget_port=budget_port,
            cash_credential_check_fn=cash_credential_check_fn,
        )
        if pool_tm is not None:
            return pool_tm, ""
        if not candidates and pool_err:
            # Keep the stable "no fallback available" wording users and tests rely on, and append
            # what the $0 subscription pool tried.
            pool_detail = (
                pool_err[len(quota_msg):].strip().strip("（）")
                if quota_msg and pool_err.startswith(quota_msg)
                else pool_err.strip().strip("（）")
            )
            detail = f"；{pool_detail}" if pool_detail else ""
            return None, f"{quota_msg}（当前无可用回退模型{detail}）"

    if not candidates:
        return None, f"{quota_msg}（当前无可用回退模型）"

    detail_str = "、".join(tried_details[:6])
    suffix = (
        f"（已按回退链尝试 {detail_str}，均不可用或处于额度冷却）"
        if detail_str
        else "（当前未配置可用回退模型）"
    )
    return None, f"{quota_msg}{suffix}"
