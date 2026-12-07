"""Subscription-unavailable model fallback and fallback-notice surfacing for automations.

Only automation turns (AutomationExecutor first turns and server-initiated
notification turns belonging to an automation execution) fall back to the
user's configured ``fallback_models`` when the primary model fails due to an
unavailable subscription (``oauth_reauth_required``,
``oauth_plan_no_api_access``, ``oauth_refresh_unavailable``, or the messaging
flagged-subscription gate). Interactive chat turns keep failing loudly.

Known limitation: if a report-back turn arrives after its automation execution
has already reached a terminal state and triggers subscription fallback, the
notice remains in that turn's run metadata (``subscription_fallback``) without
updating the already-settled execution summary or delivery text.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from fastapi import HTTPException
from psycopg.rows import dict_row

from src.server.database.pool import get_db_connection
from src.server.services.llm import thread_model, user_models
from src.server.services.llm.availability import (
    model_resolves,
    raise_oauth_reauth_required,
)
from src.server.services.llm.clients import subscription_route
from src.server.services.llm.config import deployment_llm, resolve_llm_config
from src.server.services.llm.user_models import ModelSource
from src.server.utils.pg_sanitize import normalize_uuid

logger = logging.getLogger(__name__)

SUBSCRIPTION_UNAVAILABLE_REFUSALS = frozenset(
    {
        "oauth_reauth_required",
        "oauth_plan_no_api_access",
        "oauth_refresh_unavailable",
    }
)

_EXCERPT_MAX_CHARS = 800


def is_subscription_unavailable_error(exc: BaseException) -> bool:
    """Return True when *exc* is a subscription-unavailable HTTP refusal."""
    return (
        isinstance(exc, HTTPException)
        and isinstance(exc.detail, dict)
        and exc.detail.get("type") in SUBSCRIPTION_UNAVAILABLE_REFUSALS
    )


def format_subscription_fallback_notice(
    original_model: str, fallback_model: str
) -> str:
    """Build the user-visible notice recorded on execution results/deliveries."""
    sep = "" if original_model.endswith("订阅") else " "
    return (
        f"{original_model}{sep}的登录已失效，本次改用 {fallback_model}；"
        f"请到设置里重新连接"
    )


def build_subscription_fallback_record(
    *,
    original_model: str,
    fallback_model: str,
    provider: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Build the structured metadata payload stored on ``conversation_responses``."""
    return {
        "original_model": original_model,
        "fallback_model": fallback_model,
        "provider": provider,
        "reason": reason,
        "notice": format_subscription_fallback_notice(original_model, fallback_model),
    }


def is_automation_executor_turn(
    request: Any, run_metadata: Mapping[str, Any] | None
) -> bool:
    """Return True when ``astream_ptc_workflow`` is running an automation firing."""
    if isinstance(run_metadata, Mapping) and run_metadata.get(
        "automation_execution_id"
    ):
        return True
    origin = getattr(request, "origin", None)
    return getattr(origin, "type", None) == "automation"


def build_flagged_subscription_error(
    subscription: Any, code: str | None
) -> HTTPException:
    """Build the exact ``oauth_reauth_required`` HTTPException from ``availability``."""
    try:
        raise_oauth_reauth_required(subscription, None, code)
    except HTTPException as exc:
        return exc
    raise AssertionError("raise_oauth_reauth_required must raise HTTPException")


def _strip_custom_models(prefs: Mapping[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of *prefs* without user custom models/providers."""
    if not (prefs.get("custom_models") or prefs.get("custom_providers")):
        return dict(prefs)
    return {
        k: v
        for k, v in prefs.items()
        if k not in ("custom_models", "custom_providers")
    }


async def _subscription_provider_for_model(
    user_id: str,
    model_name: str,
    prefs: dict[str, Any],
    *,
    ignore_custom_models: bool = False,
) -> str | None:
    """Return the subscription provider ID serving *model_name*, or ``None``."""
    try:
        from src.llms.llm import LLM as LLMFactory

        mc = LLMFactory.get_model_config()
        source, entry = await user_models.classify_model(
            user_id,
            model_name,
            _pref_cache=prefs,
            **({"ignore_custom_models": True} if ignore_custom_models else {}),
        )
        route = subscription_route(
            model_name,
            mc,
            custom_entry=entry if source == ModelSource.CUSTOM else None,
        )
        return route.subscription.id if route is not None else None
    except Exception:
        logger.debug(
            "[AUTOMATION_SUB_FALLBACK] Could not inspect subscription route for %r",
            model_name,
            exc_info=True,
        )
        return None


_REAUTH_MODEL_RE = re.compile(r"Reconnect it to use '([^']+)'")

_resolved_effective_model: ContextVar[list[str] | None] = ContextVar(
    "_resolved_effective_model", default=None
)


@contextmanager
def capture_resolved_effective_model():
    """Capture ``selection.effective_model`` selected inside ``resolve_llm_config``."""
    sink: list[str] = []
    token = _resolved_effective_model.set(sink)
    try:
        yield sink
    finally:
        _resolved_effective_model.reset(token)


def note_resolved_effective_model(model_name: str | None) -> None:
    """Record the effective model chosen by ``resolve_llm_config`` when captured."""
    sink = _resolved_effective_model.get()
    if sink is not None and isinstance(model_name, str) and model_name.strip():
        sink[:] = [model_name.strip()]


def extract_rejected_model_from_exc(exc: BaseException) -> str | None:
    """Extract the model name from ``oauth_reauth_required`` error text when present."""
    if not isinstance(exc, HTTPException) or not isinstance(exc.detail, Mapping):
        return None
    msg = exc.detail.get("message")
    if not isinstance(msg, str):
        return None
    match = _REAUTH_MODEL_RE.search(msg)
    return match.group(1) if match else None


def _is_quota_outage(exc: HTTPException) -> bool:
    return (
        exc.status_code == 503
        and isinstance(exc.detail, dict)
        and exc.detail.get("type") == "service_unavailable"
    )


async def load_fallback_prefs_or_reraise(
    user_id: str,
    exc: BaseException,
    *,
    context: str = "",
) -> dict[str, Any]:
    """Load user model preferences for fallback; re-raise *exc* if the read fails."""
    try:
        return await user_models.get_model_preference(user_id)
    except Exception as pref_exc:
        logger.warning(
            "[AUTOMATION_SUB_FALLBACK] Failed loading fallback_models (%s); "
            "re-raising original refusal (%s)",
            context or f"user={user_id}",
            type(pref_exc).__name__,
            exc_info=True,
        )
        raise exc from pref_exc


async def resolve_with_subscription_fallback(
    *,
    user_id: str,
    prefs: dict[str, Any],
    original_model: str | None,
    failed_provider: str | None,
    reason: str | None,
    resolve_candidate: Callable[[str], Awaitable[Any]],
    exc_to_raise: BaseException,
    model_resolves_fn: Callable[[dict[str, Any], str], bool] = model_resolves,
    failed_subject: str | None = None,
    ignore_custom_models: bool = False,
    unattended_gate: bool = False,
    payer_user_id: str | None = None,
    channel_platform: str | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Try each usable fallback model not on *failed_provider*.

    Uses the user's saved ``prefs['fallback_models']`` when present (an explicit
    empty list ``[]`` disables fallback when ``unattended_gate`` is False). When
    ``unattended_gate`` is True, candidate selection and live admission go through
    the unified admin-whitelisted ``$0`` OAuth subscription pool and
    ``acquire_fallback_candidate_live``.

    Raises *exc_to_raise* if no fallback candidate can serve the turn.
    """
    if unattended_gate:
        from src.dalton.llm.unattended_fallback import (
            acquire_fallback_candidate_live,
            resolve_unattended_fallback_chain,
            route_fingerprint_to_dict,
        )

        candidates = resolve_unattended_fallback_chain(
            primary_model=original_model,
            user_id=user_id,
            ignore_custom_models=True,
        )
    else:
        saved_candidates = prefs.get("fallback_models")
        if saved_candidates is None:
            llm_cfg = deployment_llm()
            candidates = list(llm_cfg.fallback) if llm_cfg and llm_cfg.fallback else []
        else:
            candidates = saved_candidates
    if not isinstance(candidates, list) or not candidates:
        raise exc_to_raise

    filter_prefs = _strip_custom_models(prefs) if ignore_custom_models else prefs

    if not failed_provider and original_model:
        failed_provider = await _subscription_provider_for_model(
            user_id,
            original_model,
            filter_prefs,
            **({"ignore_custom_models": True} if ignore_custom_models else {}),
        )

    use_cap_cooldown = bool(unattended_gate and not channel_platform)
    deferred_capacity_queue: list[tuple[Any, ...]] = []

    def _build_record(chosen_model: str, final_admission: Any) -> dict[str, Any]:
        orig_label = (
            failed_subject
            or original_model
            or (f"{failed_provider} 订阅" if failed_provider else "当前订阅")
        )
        if channel_platform:
            from src.dalton.llm.unattended_fallback import (
                format_channel_quota_fallback_notice,
            )

            rec: dict[str, Any] = {
                "scope": "channel_chat",
                "platform": channel_platform,
                "original_model": orig_label,
                "fallback_model": chosen_model,
                "provider": failed_provider,
                "reason": reason,
                "notice_kind": "oauth_auth_unavailable",
                "reset_at": None,
                "notice": format_channel_quota_fallback_notice(
                    original_model=orig_label,
                    fallback_model=chosen_model,
                    kind="oauth_auth_unavailable",
                ),
            }
        else:
            rec = build_subscription_fallback_record(
                original_model=orig_label,
                fallback_model=chosen_model,
                provider=failed_provider,
                reason=reason,
            )
        if final_admission is not None and final_admission.route is not None:
            rec["selected_route"] = route_fingerprint_to_dict(final_admission.route)
        logger.warning(
            "[AUTOMATION_SUB_FALLBACK] user=%s primary=%r (%s provider=%s) -> fallback=%r",
            user_id,
            orig_label,
            reason,
            failed_provider,
            chosen_model,
        )
        return rec

    async def _resolve_and_verify(
        candidate: str,
        admission: Any,
        *,
        allow_capacity_cooled: bool,
    ) -> tuple[Any, dict[str, Any]] | None:
        try:
            config = await resolve_candidate(candidate)
        except HTTPException as cand_exc:
            if _is_quota_outage(cand_exc):
                raise
            logger.debug(
                "[AUTOMATION_SUB_FALLBACK] Candidate %r failed for user=%s: %s",
                candidate,
                user_id,
                cand_exc.detail,
            )
            return None
        except ValueError as cand_exc:
            logger.debug(
                "[AUTOMATION_SUB_FALLBACK] Candidate %r invalid for user=%s: %s",
                candidate,
                user_id,
                cand_exc,
            )
            return None
        except Exception as cand_exc:
            logger.warning(
                "[AUTOMATION_SUB_FALLBACK] Candidate %r resolution raised %s for user=%s: %s",
                candidate,
                type(cand_exc).__name__,
                user_id,
                cand_exc,
            )
            return None

        if getattr(config, "llm_client", None) is None:
            builder = getattr(config, "get_llm_client", None)
            if not callable(builder):
                logger.debug(
                    "[AUTOMATION_SUB_FALLBACK] Candidate %r resolved with llm_client=None and no builder for user=%s; skipping",
                    candidate,
                    user_id,
                )
                return None
            try:
                built_client = builder()
            except HTTPException as build_exc:
                if _is_quota_outage(build_exc):
                    raise
                logger.debug(
                    "[AUTOMATION_SUB_FALLBACK] Candidate %r client build failed for user=%s: %s",
                    candidate,
                    user_id,
                    build_exc.detail,
                )
                return None
            except Exception as build_exc:
                logger.debug(
                    "[AUTOMATION_SUB_FALLBACK] Candidate %r client build raised %s for user=%s: %s",
                    candidate,
                    type(build_exc).__name__,
                    user_id,
                    build_exc,
                )
                return None
            if built_client is None:
                logger.debug(
                    "[AUTOMATION_SUB_FALLBACK] Candidate %r client build returned None for user=%s; skipping",
                    candidate,
                    user_id,
                )
                return None

        chosen_model = getattr(getattr(config, "llm", None), "name", None) or candidate
        final_admission = admission
        if unattended_gate and chosen_model != candidate:
            if original_model and chosen_model == original_model:
                return None
            if failed_provider:
                chosen_provider = await _subscription_provider_for_model(
                    user_id,
                    chosen_model,
                    filter_prefs,
                    ignore_custom_models=True,
                )
                if chosen_provider == failed_provider:
                    return None
            final_admission = await acquire_fallback_candidate_live(
                subject_user_id=user_id,
                payer_user_id=payer_user_id or user_id,
                candidate_model=chosen_model,
                ignore_custom_models=True,
                model_pref=filter_prefs,
                **({"include_capacity_cooldown": True} if use_cap_cooldown else {}),
            )
            if not final_admission.admitted:
                logger.debug(
                    "[AUTOMATION_SUB_FALLBACK] Resolved variant %r (from %r) rejected by live admission (%s)",
                    chosen_model,
                    candidate,
                    final_admission.reason,
                )
                return None
            if (
                use_cap_cooldown
                and not allow_capacity_cooled
                and getattr(final_admission, "capacity_cooled", False)
            ):
                deferred_capacity_queue.append(("resolved", config, chosen_model, final_admission))
                return None

        return config, _build_record(chosen_model, final_admission)

    seen: set[str] = set()
    for raw_candidate in candidates:
        if not isinstance(raw_candidate, str):
            continue
        candidate = raw_candidate.strip()
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)

        if original_model and candidate == original_model:
            continue
        if not model_resolves_fn(filter_prefs, candidate):
            continue

        if failed_provider:
            cand_provider = await _subscription_provider_for_model(
                user_id,
                candidate,
                filter_prefs,
                **({"ignore_custom_models": True} if ignore_custom_models else {}),
            )
            if cand_provider == failed_provider:
                continue

        admission = None
        if unattended_gate:
            admission = await acquire_fallback_candidate_live(
                subject_user_id=user_id,
                payer_user_id=payer_user_id or user_id,
                candidate_model=candidate,
                ignore_custom_models=True,
                model_pref=filter_prefs,
                **({"include_capacity_cooldown": True} if use_cap_cooldown else {}),
            )
            if not admission.admitted:
                logger.debug(
                    "[AUTOMATION_SUB_FALLBACK] Candidate %r rejected by live admission (%s)",
                    candidate,
                    admission.reason,
                )
                continue
            if use_cap_cooldown and getattr(admission, "capacity_cooled", False):
                deferred_capacity_queue.append(("candidate", candidate, admission))
                continue

        picked_pair = await _resolve_and_verify(
            candidate, admission, allow_capacity_cooled=False
        )
        if picked_pair is not None:
            return picked_pair

    for entry in deferred_capacity_queue:
        if entry[0] == "resolved":
            _, cfg_def, chosen_def, adm_def = entry
            return cfg_def, _build_record(chosen_def, adm_def)
        _, deferred_cand, deferred_adm = entry
        picked_pair = await _resolve_and_verify(
            deferred_cand, deferred_adm, allow_capacity_cooled=True
        )
        if picked_pair is not None:
            return picked_pair

    raise exc_to_raise


async def resolve_automation_turn_llm_config(
    base_config: Any,
    user_id: str,
    request_model: str | None,
    is_byok: bool | None = None,
    *,
    reasoning_effort: str | None = None,
    fast_mode: bool | None = None,
    thread_id: str | None = None,
    enabled_subagents: list[str] | None = None,
    workspace_id: str | None = None,
    identity: Any = None,
    role: Any = "analyst",
    ignore_custom_models: bool = False,
    payer_user_id: str | None = None,
    channel_platform: str | None = None,
    run_id: str | None = None,
    task_label: str | None = None,
    execution_id: str | None = None,
    defer_cash_reservation: bool = False,
) -> tuple[Any, dict[str, Any] | None]:
    """Resolve an automation or eligible channel-chat turn's LLM config with subscription fallback."""
    from src.dalton.llm.unattended_fallback import (
        ChannelTurnQuotaFallbackController,
        acquire_fallback_candidate_live,
        format_channel_quota_fallback_notice,
        format_unattended_quota_notice,
        inspect_subscription_availability,
        is_terminal_auth_http_error,
        resolve_unattended_fallback_chain,
        route_fingerprint_to_dict,
    )
    from src.dalton.settings import (
        is_unattended_cash_fallback_enabled,
        is_unattended_quota_fallback_enabled,
    )

    is_channel_chat = bool(channel_platform)
    unattended_cash_on = (not is_channel_chat) and is_unattended_cash_fallback_enabled()
    unattended_on = (
        is_channel_chat
        or is_unattended_quota_fallback_enabled()
        or unattended_cash_on
    )
    eff_payer_id = (
        payer_user_id
        or (getattr(identity, "recorded_as", None) if identity is not None else None)
        or user_id
    )

    def _attach_channel_controller(
        cfg_obj: Any,
        *,
        orig_model: str | None,
        prefs_map: Mapping[str, Any] | None,
        initial_rec: Mapping[str, Any] | None = None,
    ) -> Any:
        if not is_channel_chat or cfg_obj is None:
            return cfg_obj
        ctrl = ChannelTurnQuotaFallbackController(
            user_id=user_id,
            payer_user_id=eff_payer_id,
            platform=str(channel_platform),
            original_model=orig_model or getattr(getattr(cfg_obj, "llm", None), "name", None),
            model_pref=prefs_map,
            is_byok=bool(is_byok),
            reasoning_effort=reasoning_effort,
            fast_mode=fast_mode,
            initial_record=initial_rec,
        )
        try:
            setattr(cfg_obj, "_dalton_channel_quota_fallback", ctrl)
        except Exception:
            pass
        return cfg_obj

    async def _resolve(model_name: str | None, *, force_system_only: bool = False) -> Any:
        return await resolve_llm_config(
            base_config,
            user_id,
            model_name,
            is_byok,
            reasoning_effort=reasoning_effort,
            fast_mode=fast_mode,
            thread_id=thread_id,
            enabled_subagents=enabled_subagents,
            workspace_id=workspace_id,
            identity=identity,
            role=role,
            ignore_custom_models=ignore_custom_models or force_system_only,
        )

    async def _resolve_fallback_candidate(model_name: str) -> Any:
        return await _resolve(model_name, force_system_only=unattended_on)

    async def _try_unattended_cash_fallback(
        *,
        original_model: str | None,
        provider: str | None,
        reason: str | None,
        notice_kind: str,
        model_pref: Mapping[str, Any] | None = None,
    ) -> tuple[Any, dict[str, Any]] | None:
        if not unattended_cash_on:
            return None
        from src.dalton.budget.port import LOCAL_PORT
        from src.dalton.llm.unattended_cash_fallback import (
            build_cash_budget_exhausted_http_exception,
            build_unattended_cash_fallback_record,
            check_unattended_cash_fallback_eligibility,
            reserve_unattended_cash_fallback,
            resolve_cash_fallback_allow_byok,
        )

        cash_allow_byok = await resolve_cash_fallback_allow_byok(user_id, is_byok)
        failed_candidates: list[str] = []
        verdict = None
        cash_model = ""
        cfg = None
        while True:
            verdict = None
            if defer_cash_reservation:
                check = await check_unattended_cash_fallback_eligibility(
                    subject_id=eff_payer_id,
                    user_id=user_id,
                    run_id=run_id,
                    model_pref=model_pref,
                    allow_byok=cash_allow_byok,
                    excluded_models=failed_candidates or None,
                )
                if check.status != "eligible" or not check.model_name:
                    return None
                cash_model = check.model_name
            else:
                admission = await reserve_unattended_cash_fallback(
                    subject_id=eff_payer_id,
                    user_id=user_id,
                    run_id=run_id,
                    model_pref=model_pref,
                    allow_byok=cash_allow_byok,
                    excluded_models=failed_candidates or None,
                )
                if admission.status == "budget_exhausted" and admission.verdict is not None:
                    raise build_cash_budget_exhausted_http_exception(admission.verdict)
                if (
                    not admission.admitted
                    or admission.verdict is None
                    or not admission.model_name
                ):
                    return None
                verdict = admission.verdict
                cash_model = admission.model_name

            if cash_model in failed_candidates:
                if verdict is not None:
                    await LOCAL_PORT.release(eff_payer_id, str(run_id), verdict.generation)
                return None

            try:
                cfg = await _resolve_fallback_candidate(cash_model)
                if getattr(cfg, "llm_client", None) is None:
                    builder = getattr(cfg, "get_llm_client", None)
                    if not callable(builder) or builder() is None:
                        raise RuntimeError("cash fallback client unavailable")
                break
            except Exception as exc:
                if verdict is not None:
                    await LOCAL_PORT.release(eff_payer_id, str(run_id), verdict.generation)
                logger.warning(
                    "[AUTOMATION_SUB_FALLBACK] Cash fallback candidate %r failed to build (%s); trying next",
                    cash_model,
                    type(exc).__name__,
                )
                failed_candidates.append(cash_model)
                continue

        resolved_cash_model = (
            getattr(getattr(cfg, "llm", None), "name", None) or cash_model
        )
        try:
            setattr(
                cfg,
                "_dalton_unattended_cash_fallback",
                {
                    "pending": bool(defer_cash_reservation and verdict is None),
                    "verdict": verdict,
                    "model_name": resolved_cash_model,
                    "subject_id": eff_payer_id,
                    "user_id": user_id,
                    "run_id": str(run_id),
                    "allow_byok": cash_allow_byok,
                    "model_pref": dict(model_pref) if isinstance(model_pref, Mapping) else None,
                },
            )
        except Exception:
            pass
        rec = build_unattended_cash_fallback_record(
            original_model=original_model,
            provider=provider,
            reason=reason,
            notice_kind=notice_kind,
            subject_id=eff_payer_id,
            execution_id=execution_id,
            task_label=task_label,
            model_name=resolved_cash_model,
        )
        return cfg, rec

    # Pre-dispatch structured cooldown check when unattended or channel quota fallback is enabled.
    pre_prefs_cached: dict[str, Any] = {}
    probe_model_resolved: str | None = request_model
    if unattended_on:
        try:
            pre_prefs = await user_models.get_model_preference(user_id)
        except Exception:
            pre_prefs = {}
        pre_prefs_cached = pre_prefs
        default_pre_prefs = (
            _strip_custom_models(pre_prefs) if ignore_custom_models else pre_prefs
        )
        probe_model = request_model or thread_model.effective_default_model(
            default_pre_prefs
        )
        probe_model_resolved = probe_model
        if probe_model:
            use_capacity_cooldown = not is_channel_chat
            avail = await inspect_subscription_availability(
                user_id,
                probe_model,
                prefs=default_pre_prefs,
                ignore_custom_models=ignore_custom_models,
                **({"include_capacity_cooldown": True} if use_capacity_cooldown else {}),
            )
            if not avail.available:
                cands = resolve_unattended_fallback_chain(
                    primary_model=probe_model,
                    skip_cooldown_keys=[avail.cooldown_key] if avail.cooldown_key else (),
                    user_id=user_id,
                    ignore_custom_models=True,
                )

                def _build_pre_record(chosen: str, final_admission: Any) -> dict[str, Any]:
                    if avail.kind == "auth_unavailable":
                        kind = "oauth_auth_unavailable"
                    elif avail.kind == "capacity_unavailable":
                        kind = "subscription_capacity_unavailable"
                    else:
                        kind = "subscription_quota_exhausted"
                    if is_channel_chat:
                        rec: dict[str, Any] = {
                            "scope": "channel_chat",
                            "platform": channel_platform,
                            "original_model": probe_model,
                            "fallback_model": chosen,
                            "provider": avail.provider,
                            "reason": avail.refusal_code or kind,
                            "notice_kind": kind,
                            "reset_at": (
                                avail.reset_at.isoformat() if avail.reset_at is not None else None
                            ),
                            "notice": format_channel_quota_fallback_notice(
                                original_model=probe_model,
                                fallback_model=chosen,
                                kind=kind,
                                reset_at=avail.reset_at,
                            ),
                        }
                    else:
                        rec = {
                            "original_model": probe_model,
                            "fallback_model": chosen,
                            "provider": avail.provider,
                            "reason": avail.refusal_code or kind,
                            "notice_kind": kind,
                            "notice": format_unattended_quota_notice(
                                kind,
                                model_name=probe_model,
                                reset_at=avail.reset_at,
                                fallback_model=chosen,
                            ),
                        }
                    if final_admission.route is not None:
                        rec["selected_route"] = route_fingerprint_to_dict(
                            final_admission.route
                        )
                    return rec

                deferred_pre_queue: list[tuple[Any, ...]] = []

                async def _try_pre_cand(
                    cand: str,
                    admission: Any,
                    *,
                    allow_capacity_cooled: bool,
                ) -> tuple[Any, dict[str, Any]] | None:
                    try:
                        cfg = await _resolve_fallback_candidate(cand)
                    except Exception:
                        return None
                    chosen = getattr(getattr(cfg, "llm", None), "name", None) or cand
                    final_admission = admission
                    if chosen != cand:
                        if chosen == probe_model:
                            return None
                        final_admission = await acquire_fallback_candidate_live(
                            subject_user_id=user_id,
                            payer_user_id=eff_payer_id,
                            candidate_model=chosen,
                            ignore_custom_models=True,
                            model_pref=default_pre_prefs,
                            **({"include_capacity_cooldown": True} if use_capacity_cooldown else {}),
                        )
                        if not final_admission.admitted:
                            logger.debug(
                                "[AUTOMATION_SUB_FALLBACK] Resolved variant %r (from %r) rejected by live admission (%s)",
                                chosen,
                                cand,
                                final_admission.reason,
                            )
                            return None
                        if (
                            use_capacity_cooldown
                            and not allow_capacity_cooled
                            and getattr(final_admission, "capacity_cooled", False)
                        ):
                            if avail.kind != "capacity_unavailable":
                                deferred_pre_queue.append(("resolved", cfg, chosen, final_admission))
                            return None
                    record = _build_pre_record(chosen, final_admission)
                    _attach_channel_controller(
                        cfg,
                        orig_model=probe_model,
                        prefs_map=default_pre_prefs,
                        initial_rec=record,
                    )
                    return cfg, record

                for cand in cands:
                    admission = await acquire_fallback_candidate_live(
                        subject_user_id=user_id,
                        payer_user_id=eff_payer_id,
                        candidate_model=cand,
                        ignore_custom_models=True,
                        model_pref=default_pre_prefs,
                        **({"include_capacity_cooldown": True} if use_capacity_cooldown else {}),
                    )
                    if not admission.admitted:
                        continue
                    if use_capacity_cooldown and getattr(admission, "capacity_cooled", False):
                        if avail.kind != "capacity_unavailable":
                            deferred_pre_queue.append(("candidate", cand, admission))
                        continue
                    pre_pair = await _try_pre_cand(
                        cand, admission, allow_capacity_cooled=False
                    )
                    if pre_pair is not None:
                        return pre_pair

                if avail.kind != "capacity_unavailable":
                    for entry in deferred_pre_queue:
                        if entry[0] == "resolved":
                            _, cfg_d, chosen_d, adm_d = entry
                            rec_d = _build_pre_record(chosen_d, adm_d)
                            _attach_channel_controller(
                                cfg_d,
                                orig_model=probe_model,
                                prefs_map=default_pre_prefs,
                                initial_rec=rec_d,
                            )
                            return cfg_d, rec_d
                        _, def_cand, def_adm = entry
                        pre_pair = await _try_pre_cand(
                            def_cand, def_adm, allow_capacity_cooled=True
                        )
                        if pre_pair is not None:
                            return pre_pair

                # All $0 subscription candidates unavailable -> attempt cash fallback when enabled.
                # Short-term 503 capacity cooldown never triggers pay-as-you-go cash fallback.
                if avail.kind != "capacity_unavailable":
                    kind = (
                        "oauth_auth_unavailable"
                        if avail.kind == "auth_unavailable"
                        else "subscription_quota_exhausted"
                    )
                    cash_res = await _try_unattended_cash_fallback(
                        original_model=probe_model,
                        provider=avail.provider,
                        reason=avail.refusal_code or kind,
                        notice_kind=kind,
                        model_pref=default_pre_prefs,
                    )
                    if cash_res is not None:
                        return cash_res

    with capture_resolved_effective_model() as captured_model:
        try:
            resolved_cfg = await _resolve(request_model)
            _attach_channel_controller(
                resolved_cfg,
                orig_model=probe_model_resolved,
                prefs_map=pre_prefs_cached,
            )
            return resolved_cfg, None
        except HTTPException as exc:
            eligible_auth_exc = (
                is_terminal_auth_http_error(exc)
                if unattended_on
                else is_subscription_unavailable_error(exc)
            )
            if not eligible_auth_exc:
                raise
            prefs = await load_fallback_prefs_or_reraise(
                user_id, exc, context=f"user={user_id}"
            )
            default_prefs = _strip_custom_models(prefs) if ignore_custom_models else prefs
            original_model = (
                (captured_model[-1] if captured_model else None)
                or extract_rejected_model_from_exc(exc)
                or request_model
                or thread_model.effective_default_model(default_prefs)
            )
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            try:
                fb_cfg, fb_rec = await resolve_with_subscription_fallback(
                    user_id=user_id,
                    prefs=prefs,
                    original_model=original_model,
                    failed_provider=detail.get("provider"),
                    reason=detail.get("type"),
                    resolve_candidate=_resolve_fallback_candidate,
                    exc_to_raise=exc,
                    ignore_custom_models=ignore_custom_models,
                    unattended_gate=unattended_on,
                    payer_user_id=eff_payer_id,
                    channel_platform=channel_platform,
                )
            except BaseException as fb_exc:
                if fb_exc is exc and unattended_cash_on:
                    cash_res = await _try_unattended_cash_fallback(
                        original_model=original_model,
                        provider=detail.get("provider"),
                        reason=detail.get("type"),
                        notice_kind="oauth_auth_unavailable",
                        model_pref=default_prefs,
                    )
                    if cash_res is not None:
                        return cash_res
                raise
            _attach_channel_controller(
                fb_cfg,
                orig_model=original_model,
                prefs_map=default_prefs,
                initial_rec=fb_rec,
            )
            return fb_cfg, fb_rec


async def resolve_ptc_turn_llm_config(
    base_config: Any,
    user_id: str,
    request: Any,
    *,
    is_byok: bool | None = None,
    thread_id: str | None = None,
    workspace_id: str | None = None,
    identity: Any = None,
    role: Any = "analyst",
    run_metadata: dict[str, Any] | None = None,
    service_token_verified: bool = False,
    run_id: str | None = None,
    defer_cash_reservation: bool = False,
) -> tuple[Any, dict[str, Any] | None]:
    """Resolve LLM config for ``ptc_run`` with automation or channel-chat subscription fallback."""
    ignore_custom = bool(getattr(request, "llm_model_system_only", False))
    from src.dalton.llm.unattended_fallback import (
        is_unattended_turn,
        resolve_eligible_channel_quota_fallback_platform,
    )
    from src.dalton.settings import (
        is_unattended_cash_fallback_enabled,
        is_unattended_quota_fallback_enabled,
    )

    unattended_eligible = is_automation_executor_turn(request, run_metadata) or (
        (
            is_unattended_quota_fallback_enabled()
            or is_unattended_cash_fallback_enabled()
        )
        and is_unattended_turn(request, run_metadata=run_metadata)
    )
    channel_platform = resolve_eligible_channel_quota_fallback_platform(
        request,
        run_metadata=run_metadata,
        service_token_verified=service_token_verified,
        unattended_eligible=unattended_eligible,
    )
    channel_eligible = channel_platform is not None
    if unattended_eligible or channel_eligible:
        exec_id = (
            str(run_metadata.get("automation_execution_id") or "").strip() or None
            if isinstance(run_metadata, Mapping)
            else None
        )
        task_label = (
            str(run_metadata.get("automation_name") or "").strip() or None
            if isinstance(run_metadata, Mapping)
            else None
        )
        extra_kw: dict[str, Any] = {}
        if run_id is not None:
            extra_kw["run_id"] = run_id
        if task_label is not None:
            extra_kw["task_label"] = task_label
        if exec_id is not None:
            extra_kw["execution_id"] = exec_id
        if defer_cash_reservation:
            extra_kw["defer_cash_reservation"] = True
        config, fallback_record = await resolve_automation_turn_llm_config(
            base_config,
            user_id,
            getattr(request, "llm_model", None),
            is_byok,
            reasoning_effort=getattr(request, "reasoning_effort", None),
            fast_mode=getattr(request, "fast_mode", None),
            thread_id=thread_id,
            enabled_subagents=getattr(request, "subagents_enabled", None),
            workspace_id=workspace_id,
            identity=identity,
            role=role,
            ignore_custom_models=ignore_custom,
            payer_user_id=(getattr(identity, "recorded_as", None) if identity is not None else None),
            channel_platform=channel_platform if channel_eligible else None,
            **extra_kw,
        )
        if fallback_record is not None:
            run_metadata = {
                **(run_metadata or {}),
                "subscription_fallback": fallback_record,
            }
        return config, run_metadata

    config = await resolve_llm_config(
        base_config,
        user_id,
        getattr(request, "llm_model", None),
        is_byok,
        reasoning_effort=getattr(request, "reasoning_effort", None),
        fast_mode=getattr(request, "fast_mode", None),
        thread_id=thread_id,
        enabled_subagents=getattr(request, "subagents_enabled", None),
        workspace_id=workspace_id,
        identity=identity,
        role=role,
        ignore_custom_models=ignore_custom,
    )
    return config, run_metadata


def _notice_from_metadata(metadata: Any) -> str | None:
    if not isinstance(metadata, Mapping):
        return None
    fb = metadata.get("subscription_fallback")
    if isinstance(fb, Mapping):
        notice = fb.get("notice")
        if isinstance(notice, str) and notice.strip():
            return notice.strip()
    return None


def execution_has_fallback_marker(exec_row: Mapping[str, Any] | None) -> bool:
    """Return True when an execution's ``delivery`` JSONB records a fallback occurrence."""
    if not isinstance(exec_row, Mapping):
        return False
    delivery = exec_row.get("delivery")
    return isinstance(delivery, Mapping) and bool(delivery.get("subscription_fallback"))


async def mark_execution_subscription_fallback(
    execution_id: str,
    *,
    conn: Any = None,
) -> None:
    """Stamp ``subscription_fallback: true`` onto ``automation_executions.delivery`` inside START."""
    exec_uuid = normalize_uuid(str(execution_id or "").strip())
    if exec_uuid is None:
        return
    sql = """
        UPDATE automation_executions
        SET delivery = jsonb_set(
            COALESCE(delivery, '{}'::jsonb),
            '{subscription_fallback}',
            'true'::jsonb,
            true
        )
        WHERE automation_execution_id = %s::uuid
    """
    if conn is not None:
        async with conn.cursor() as cur:
            await cur.execute(sql, (exec_uuid,))
        return
    async with get_db_connection() as own:
        async with own.cursor() as cur:
            await cur.execute(sql, (exec_uuid,))


def _is_cash_fallback_metadata(metadata: Any) -> bool:
    if not isinstance(metadata, Mapping):
        return False
    fb = metadata.get("subscription_fallback")
    if not isinstance(fb, Mapping):
        return False
    return fb.get("cash_fallback") is True or fb.get("scope") == "unattended_cash_fallback"


def _has_recorded_cash_model(metadata: Any) -> bool:
    if not isinstance(metadata, Mapping):
        return False
    return bool(str(metadata.get("unattended_cash_fallback_model") or "").strip())


def _cash_fallback_model_from_metadata(metadata: Any) -> str:
    """Read the cash fallback model explicitly recorded on run metadata.

    Only reads ``subscription_fallback`` when that record itself represents a
    cash fallback (never a ``$0`` subscription fallback), and otherwise reads
    ``unattended_cash_fallback_model`` persisted from the shared ``CreditLease``.
    """
    if not isinstance(metadata, Mapping):
        return ""
    if _is_cash_fallback_metadata(metadata):
        fb = metadata.get("subscription_fallback")
        if isinstance(fb, Mapping):
            raw = str(fb.get("model_name") or fb.get("fallback_model") or "").strip()
            if raw:
                return raw
    raw_lease_model = str(metadata.get("unattended_cash_fallback_model") or "").strip()
    if raw_lease_model:
        return raw_lease_model
    return ""


def _cash_fallback_model_from_active_lease(run_ids: list[str]) -> str:
    """Read ``unattended_fallback_model`` from the active shared ``CreditLease`` when available."""
    try:
        from ptc_agent.agent.middleware.credit_gate import current_credit_gate

        gate = current_credit_gate.get()
        lease = getattr(gate, "lease", None) if gate is not None else None
        if lease is None or not getattr(lease, "is_unattended_fallback", False):
            return ""
        lease_run = str(getattr(lease, "run_ref", "") or "").strip()
        if run_ids and lease_run and lease_run not in run_ids:
            return ""
        return str(getattr(lease, "unattended_fallback_model", "") or "").strip()
    except Exception:
        return ""


async def get_execution_fallback_notice(
    execution_id: str,
    *,
    thread_id: str | None = None,
    run: Mapping[str, Any] | None = None,
    exec_row: Mapping[str, Any] | None = None,
) -> str | None:
    """Return deduplicated fallback notices across turns of *execution_id* in order.

    Skips querying ``conversation_responses`` when neither the settling *run*
    nor *exec_row* carries a fallback marker, and scopes DB lookups by
    ``conversation_thread_id`` so PostgreSQL uses its thread index.
    """
    from decimal import Decimal
    from src.dalton.settings import is_unattended_cash_fallback_enabled

    run_meta = (run or {}).get("metadata") if isinstance(run, Mapping) else None
    run_notice = _notice_from_metadata(run_meta)
    run_is_cash = _is_cash_fallback_metadata(run_meta) or _has_recorded_cash_model(run_meta)
    cash_switch_on = is_unattended_cash_fallback_enabled()
    if (
        not run_notice
        and not run_is_cash
        and not execution_has_fallback_marker(exec_row)
        and not cash_switch_on
    ):
        return None

    exec_text = str(execution_id or "").strip()
    tid_uuid = normalize_uuid(str(thread_id or "").strip()) if thread_id else None
    settling_rid = (
        str(run.get("conversation_response_id") or run.get("run_id") or "").strip() or None
        if isinstance(run, Mapping)
        else None
    )
    notices: list[str] = []
    seen: set[str] = set()
    cash_run_ids: list[str] = []
    cash_seen_ids: set[str] = set()
    cash_model_name: str | None = None

    def _add(notice: str | None) -> None:
        if notice and notice not in seen:
            seen.add(notice)
            notices.append(notice)

    def _note_cash_run(meta: Any, rid: Any) -> None:
        nonlocal cash_model_name
        found_model = _cash_fallback_model_from_metadata(meta)
        if not cash_model_name:
            cash_model_name = found_model
        clean_rid = str(rid or "").strip()
        if clean_rid and clean_rid not in cash_seen_ids:
            cash_seen_ids.add(clean_rid)
            cash_run_ids.append(clean_rid)

    if exec_text:
        thread_clause = "AND r.conversation_thread_id = %(tid)s::uuid" if tid_uuid else ""
        params: dict[str, Any] = {"eid": exec_text}
        if tid_uuid:
            params["tid"] = tid_uuid
        try:
            async with get_db_connection() as conn:
                async with conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        f"""
                        SELECT r.conversation_response_id::text AS run_id,
                               r.metadata,
                               COALESCE(dbr.is_unattended_fallback, FALSE) AS has_cash_reservation
                        FROM conversation_responses r
                        LEFT JOIN dalton_budget_reservations dbr
                          ON dbr.run_ref = r.conversation_response_id
                         AND dbr.is_unattended_fallback = TRUE
                        WHERE (
                            r.metadata ? 'subscription_fallback'
                            OR r.metadata ? 'unattended_cash_fallback_model'
                            OR dbr.is_unattended_fallback = TRUE
                        )
                          {thread_clause}
                          AND (
                            r.metadata->>'automation_execution_id' = %(eid)s
                            OR r.metadata->'subscription_fallback'->>'execution_id' = %(eid)s
                            OR split_part(COALESCE(r.metadata->'automation_delivery'->>'id', ''), '.', 1) = %(eid)s
                            OR EXISTS (
                              SELECT 1
                              FROM jsonb_array_elements(
                                CASE
                                  WHEN jsonb_typeof(r.metadata->'automation_earlier_runs') = 'array'
                                  THEN r.metadata->'automation_earlier_runs'
                                  ELSE '[]'::jsonb
                                END
                              ) AS elem
                              WHERE split_part(COALESCE(elem->>'id', ''), '.', 1) = %(eid)s
                            )
                            OR r.conversation_response_id IN (
                              SELECT e.conversation_response_id
                              FROM automation_executions e
                              WHERE e.automation_execution_id::text = %(eid)s
                                AND e.conversation_response_id IS NOT NULL
                            )
                          )
                        ORDER BY r.run_seq ASC NULLS LAST,
                                 r.created_at ASC,
                                 r.turn_index ASC,
                                 r.attempt_no ASC
                        """,
                        params,
                    )
                    rows = await cur.fetchall()
            for row in rows or ():
                if not isinstance(row, Mapping):
                    continue
                row_meta = row.get("metadata")
                has_cash_res = bool(row.get("has_cash_reservation"))
                if (
                    _is_cash_fallback_metadata(row_meta)
                    or _has_recorded_cash_model(row_meta)
                    or has_cash_res
                ):
                    _note_cash_run(row_meta, row.get("run_id"))
                else:
                    _add(_notice_from_metadata(row_meta))
        except Exception:
            logger.debug(
                "[AUTOMATION_SUB_FALLBACK] Failed reading fallback notice for execution_id=%s",
                execution_id,
                exc_info=True,
            )

    if run_is_cash:
        _note_cash_run(run_meta, settling_rid)
    else:
        _add(run_notice)

    if cash_model_name is not None:
        from src.dalton.budget.service import get_run_actual_cash_usd
        from src.dalton.llm.unattended_cash_fallback import (
            format_cash_fallback_summary_line,
        )

        if not cash_model_name:
            cash_model_name = _cash_fallback_model_from_active_lease(cash_run_ids)

        total_charge: Decimal | None = None
        for rid in cash_run_ids:
            try:
                charge = await get_run_actual_cash_usd(rid)
            except Exception:
                charge = None
            if charge is not None:
                total_charge = (total_charge or Decimal("0")) + charge
        cash_line = format_cash_fallback_summary_line(
            charge_usd=total_charge,
            model_name=cash_model_name,
        )
        if cash_line not in seen:
            seen.add(cash_line)
            notices.insert(0, cash_line)

    return "\n".join(notices) if notices else None


def _bounded_text(text: str, *, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars == 1:
        return "…"
    return text[: max_chars - 1].rstrip() + "…"


def _deduplicate_leading_notice(
    notice: str, existing: str | None, *, max_chars: int | None = None
) -> str | None:
    """Return *notice* unless *existing* already begins with the full notice
    (or its truncated form when *max_chars* is set)."""
    stripped_notice = notice.strip()
    if not stripped_notice:
        return None
    if not existing or not existing.strip():
        return stripped_notice
    stripped_existing = existing.strip()
    if stripped_existing == stripped_notice or stripped_existing.startswith(
        f"{stripped_notice}\n"
    ):
        return None
    if max_chars is not None and len(stripped_notice) > max_chars > 1:
        truncated = stripped_notice[: max_chars - 1].rstrip() + "…"
        if stripped_existing == truncated:
            return None
    return stripped_notice


def prepend_fallback_notice_to_excerpt(
    notice: str, answer_excerpt: str | None, *, max_chars: int = _EXCERPT_MAX_CHARS
) -> str:
    """Prepend *notice* to *answer_excerpt* strictly bounded by *max_chars* without duplicating leading notices."""
    if max_chars <= 0:
        return ""
    to_prepend = _deduplicate_leading_notice(notice, answer_excerpt, max_chars=max_chars)
    if to_prepend is None:
        return _bounded_text(answer_excerpt or "", max_chars=max_chars)
    if not answer_excerpt or len(to_prepend) + 1 >= max_chars:
        return _bounded_text(to_prepend, max_chars=max_chars)
    combined = f"{to_prepend}\n{answer_excerpt}"
    if len(combined) <= max_chars:
        return combined
    limit = max_chars - 1
    cut = combined[:limit]
    min_cut = len(to_prepend) + 1
    if len(cut) > min_cut:
        space = cut.rfind(" ", min_cut)
        if space > min_cut:
            cut = cut[:space]
    trimmed = cut.rstrip(" ,;:-")
    if len(trimmed) < min_cut:
        trimmed = cut
    return trimmed + "…"


def prepend_fallback_notice_to_text(notice: str, text: str | None) -> str:
    """Prepend *notice* to delivery text without duplicating an already-present leading notice."""
    to_prepend = _deduplicate_leading_notice(notice, text)
    if to_prepend is None:
        return text or ""
    if text and text.strip():
        return f"{to_prepend}\n\n{text}"
    return to_prepend


async def apply_execution_fallback_notice(
    execution_id: str,
    *,
    thread_id: str | None = None,
    run: Mapping[str, Any] | None = None,
    exec_row: Mapping[str, Any] | None = None,
    excerpt: str | None = None,
    text: str | None = None,
    include_text: bool = False,
) -> tuple[str | None, str | None]:
    """Query fallback notices for *execution_id* and prepend them to *excerpt* (and *text* when *include_text* is True)."""
    notice = await get_execution_fallback_notice(
        execution_id, thread_id=thread_id, run=run, exec_row=exec_row
    )
    if not notice:
        return excerpt, text
    new_excerpt = prepend_fallback_notice_to_excerpt(notice, excerpt)
    new_text = prepend_fallback_notice_to_text(notice, text) if include_text else text
    return new_excerpt, new_text


async def _has_started_response_in_db(
    execution_id: str,
    *,
    thread_id: str | None = None,
    conn: Any = None,
) -> bool:
    """Return True if ``conversation_responses`` has any row whose metadata names *execution_id*."""
    exec_text = str(execution_id or "").strip()
    if not exec_text:
        return False
    tid_uuid = normalize_uuid(str(thread_id or "").strip()) if thread_id else None
    if tid_uuid:
        sql = """
            SELECT 1 AS started
            FROM conversation_responses
            WHERE conversation_thread_id = %s::uuid
              AND metadata->>'automation_execution_id' = %s
            LIMIT 1
        """
        sql_params: tuple[Any, ...] = (tid_uuid, exec_text)
    else:
        sql = """
            SELECT 1 AS started
            FROM conversation_responses
            WHERE metadata->>'automation_execution_id' = %s
            LIMIT 1
        """
        sql_params = (exec_text,)

    async def _query(c: Any) -> bool:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, sql_params)
            row = await cur.fetchone()
            if row is None:
                return False
            if isinstance(row, (Mapping, tuple, list)):
                return bool(row)
            raise TypeError(f"Unsupported fetchone() result type: {type(row)!r}")

    if conn is not None:
        if not callable(getattr(conn, "cursor", None)):
            raise TypeError(f"Unsupported DB connection without cursor(): {type(conn)!r}")
        return await _query(conn)

    async with get_db_connection() as own:
        return await _query(own)


async def execution_has_started_run(
    execution_id: str,
    *,
    thread_id: str | None = None,
    run_id: str | None = None,
    settled_row: Mapping[str, Any] | None = None,
    conn: Any = None,
) -> bool:
    """Return True once *execution_id* has had a turn enter START in ``conversation_responses``."""
    if run_id is not None and str(run_id).strip():
        return True
    if isinstance(settled_row, Mapping):
        linked_run = settled_row.get("conversation_response_id")
        if linked_run is not None and str(linked_run).strip():
            return True
        if not thread_id and settled_row.get("conversation_thread_id") is not None:
            thread_id = str(settled_row.get("conversation_thread_id"))
    return await _has_started_response_in_db(execution_id, thread_id=thread_id, conn=conn)


async def release_claimed_signals_on_executor_failed_settle(
    conn: Any,
    *,
    automation: Mapping[str, Any],
    execution_id: str,
    thread_id: str | None = None,
    run_id: str | None = None,
    settled_row: Mapping[str, Any] | None = None,
) -> int:
    """Release signals claimed by a Dalton execution only on synchronous executor pre-START ``failed`` settle."""
    if not isinstance(automation, Mapping):
        return 0
    from src.dalton.autonomy.preflight import is_dalton_automation
    from src.dalton.database import watch as watch_db

    if not is_dalton_automation(dict(automation)):
        return 0
    if await execution_has_started_run(
        execution_id,
        thread_id=thread_id,
        run_id=run_id,
        settled_row=settled_row,
        conn=conn,
    ):
        logger.info(
            "[AUTOMATION_SUB_FALLBACK] Keeping claimed signal(s) after START for execution_id=%s",
            execution_id,
        )
        return 0
    released = await watch_db.release_signals_claimed_by(execution_id, conn=conn)
    if released:
        logger.info(
            "[AUTOMATION_SUB_FALLBACK] Released %d pre-START claimed signal(s) on failed settle for execution_id=%s",
            released,
            execution_id,
        )
    return released
