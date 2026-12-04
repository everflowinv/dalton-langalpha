"""Internal LLM completion endpoint for Dalton host-side data tasks.

Allows trusted host scripts (without direct OpenClaw gateway access) to call
subscription/OAuth models through ``dalton_complete`` under the PM user's
background budget gate and journal.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
import json
import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, create_model

from src.dalton.app.channels_router import require_channel_service_token
from src.dalton.capabilities import CapabilityId, require_capability_dep
from src.dalton.llm.complete import (
    DaltonCompleteResult,
    _merge_attempt_usage,
    claim_completion_journal,
    dalton_complete,
    finalize_claimed_completion_journal,
)
from src.dalton.settings import get_dalton_config

logger = logging.getLogger(__name__)

internal_llm_router = APIRouter(
    prefix="/internal/llm",
    tags=["Dalton Internal LLM"],
    dependencies=[Depends(require_capability_dep(CapabilityId.DATA_JOBS))],
)


def get_allowed_host_oauth_models() -> frozenset[str]:
    """Return OAuth model allowlist configured under `internal_llm.allowed_models` in `dalton.yaml`."""
    raw = get_dalton_config().internal_llm.allowed_models
    return frozenset(str(m).strip() for m in raw if str(m).strip())


class InternalLLMCompleteRequest(BaseModel):
    """Request body for ``POST /api/v1/dalton/internal/llm/complete``."""

    model: str = Field(..., min_length=1)
    system_prompt: str | None = None
    user_prompt: str = Field(..., min_length=1)
    response_schema: dict[str, Any] | None = None
    purpose: str = Field(default="host_data_task", min_length=1, max_length=128)
    timeout_s: float = Field(default=180.0, gt=0.0, le=1800.0)


class InternalLLMCompleteResponse(BaseModel):
    """Normalized completion envelope returned to host-side data tasks."""

    ok: bool
    text: str | None = None
    model: str
    status: Literal[
        "done",
        "indeterminate",
        "in_flight",
        "budget_exhausted",
        "failed",
        "conflict",
    ]
    error: str | None = None


def _json_schema_node_to_type(
    schema: dict[str, Any], *, model_name: str
) -> Any:
    """Recursively map JSON Schema (lowercase or Gemini uppercase) to Python types."""
    schema_type = str(schema.get("type", "")).strip().lower()
    if schema_type == "string":
        return str
    if schema_type == "integer":
        return int
    if schema_type == "number":
        return float
    if schema_type == "boolean":
        return bool
    if schema_type == "array":
        items = schema.get("items")
        if isinstance(items, dict):
            item_type = _json_schema_node_to_type(
                items, model_name=f"{model_name}Item"
            )
            return list[item_type]  # type: ignore[valid-type]
        return list[Any]
    if schema_type == "object" or isinstance(schema.get("properties"), dict):
        props = schema.get("properties")
        if not isinstance(props, dict) or not props:
            return dict[str, Any]
        required_raw = schema.get("required")
        required = set(required_raw) if isinstance(required_raw, list) else set()
        fields: dict[str, tuple[Any, Any]] = {}
        for key, prop_schema in props.items():
            if not isinstance(key, str) or not isinstance(prop_schema, dict):
                raise ValueError(f"Invalid property definition in response_schema: {key!r}")
            field_type = _json_schema_node_to_type(
                prop_schema, model_name=f"{model_name}_{key}"
            )
            if key in required:
                fields[key] = (field_type, ...)
            else:
                fields[key] = (field_type | None, None)
        return create_model(model_name, **fields)  # type: ignore[call-overload]
    return Any


def json_schema_to_pydantic_model(
    schema: dict[str, Any],
) -> type[BaseModel]:
    """Build a dynamic Pydantic BaseModel from a root object JSON Schema."""
    if not isinstance(schema, dict):
        raise ValueError("response_schema must be a JSON object")
    built = _json_schema_node_to_type(schema, model_name="HostTaskResponse")
    if isinstance(built, type) and issubclass(built, BaseModel):
        return built
    raise ValueError("response_schema root must define an object with properties")


def _format_error_message(error: str | None, error_kind: str | None, status: str) -> str:
    """Include error category in the returned error string when a call fails."""
    category = (error_kind or status or "failed").strip()
    detail = (error or "").strip()
    if detail and category.lower() in detail.lower():
        return detail
    if detail:
        return f"{category}: {detail}"
    return category


def _serialize_result_text(text: str | None, data: Any) -> str | None:
    if isinstance(text, str) and text.strip():
        return text
    if data is not None:
        if isinstance(data, BaseModel):
            return data.model_dump_json()
        return json.dumps(data, ensure_ascii=False)
    return text


def _build_complete_response(
    result: Any,
    *,
    fallback_model: str,
) -> InternalLLMCompleteResponse:
    if result.ok:
        return InternalLLMCompleteResponse(
            ok=True,
            text=_serialize_result_text(result.text, result.data),
            model=result.model or fallback_model,
            status=result.status,  # type: ignore[arg-type]
            error=None,
        )
    return InternalLLMCompleteResponse(
        ok=False,
        text=_serialize_result_text(result.text, result.data),
        model=result.model or fallback_model,
        status=result.status,  # type: ignore[arg-type]
        error=_format_error_message(result.error, result.error_kind, result.status),
    )


@internal_llm_router.post("/complete", response_model=InternalLLMCompleteResponse)
async def internal_llm_complete(
    payload: InternalLLMCompleteRequest,
    _: None = Depends(require_channel_service_token),
) -> InternalLLMCompleteResponse:
    """Run a host data task completion via ``dalton_complete`` for whitelisted OAuth models."""
    requested_model = payload.model.strip()
    allowed_models = get_allowed_host_oauth_models()
    if requested_model not in allowed_models:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Model {requested_model!r} is not allowed on internal host LLM endpoint. "
                f"Allowed: {sorted(allowed_models)}"
            ),
        )

    schema_model: type[BaseModel] | None = None
    if payload.response_schema is not None:
        try:
            schema_model = json_schema_to_pydantic_model(payload.response_schema)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    from src.dalton.access_tiers import get_primary_admin_user_id

    primary_admin_id = await get_primary_admin_user_id()
    if not primary_admin_id:
        raise HTTPException(
            status_code=503,
            detail="Primary administrator is not configured for internal LLM calls.",
        )

    from src.dalton.llm.unattended_fallback import (
        get_admin_subscription_whitelist,
        inspect_subscription_availability,
        is_complete_result_quota_or_auth_trigger,
        is_verified_system_subscription_model,
        resolve_unattended_fallback_chain,
    )
    from src.dalton.settings import is_unattended_quota_fallback_enabled

    unattended_on = is_unattended_quota_fallback_enabled()
    if not unattended_on:
        result = await dalton_complete(
            user_id=primary_admin_id,
            system_prompt=payload.system_prompt,
            user_prompt=payload.user_prompt,
            model=requested_model,
            response_schema=schema_model,
            slot="background",
            purpose=payload.purpose,
            timeout_s=payload.timeout_s,
        )
        return _build_complete_response(result, fallback_model=requested_model)

    configured_order = [m for m in get_admin_subscription_whitelist() if m in allowed_models]
    for m in sorted(allowed_models):
        if m not in configured_order:
            configured_order.append(m)

    # Atomically claim the single journal record keyed by the original request
    # (requested_model + purpose + system_prompt + user_prompt + response_schema)
    # BEFORE selecting a primary/fallback model so concurrent duplicates cannot
    # race across models and independent requests for different models stay isolated.
    try:
        claim_action, early_result, claimed_journal = await claim_completion_journal(
            user_id=primary_admin_id,
            purpose=payload.purpose,
            requested_model=requested_model,
            system_prompt=payload.system_prompt,
            user_prompt=payload.user_prompt,
            response_schema=schema_model,
            slot="background",
            ignore_custom_models=True,
        )
    except Exception as exc:
        logger.warning(
            "[InternalLLM] Failed claiming completion journal for %s (%s); refusing provider dispatch",
            requested_model,
            type(exc).__name__,
        )
        return InternalLLMCompleteResponse(
            ok=False,
            text=None,
            model=requested_model,
            status="failed",
            error=_format_error_message(
                f"Completion journal unavailable ({type(exc).__name__}); retry later",
                "journal_unavailable",
                "failed",
            ),
        )

    if claim_action != "claimed" or claimed_journal is None:
        if early_result is not None:
            return _build_complete_response(early_result, fallback_model=requested_model)
        return InternalLLMCompleteResponse(
            ok=False,
            text=None,
            model=requested_model,
            status="failed",
            error=_format_error_message(
                f"Unexpected completion journal claim state {claim_action!r}",
                "journal_unavailable",
                "failed",
            ),
        )

    active_model = requested_model
    actual_model = requested_model
    active_call_trace: dict[str, Any] | None = None
    succeeded_result: DaltonCompleteResult | None = None
    any_indeterminate = False
    accumulated_usage: dict[str, Any] = {}
    accumulated_call_records: list[dict[str, Any]] = []
    total_cash = Decimal("0")
    total_notional = Decimal("0")

    def _append_trace_call_records(trace: dict[str, Any] | None) -> None:
        if not isinstance(trace, dict):
            return
        recs = trace.get("call_records")
        if not isinstance(recs, list):
            return
        for rec in recs:
            if not isinstance(rec, dict):
                continue
            item = dict(rec)
            item["call_seq"] = len(accumulated_call_records) + 1
            accumulated_call_records.append(item)

    def _did_active_call_enter_provider(trace: dict[str, Any] | None) -> bool:
        if trace is None:
            return False
        if trace.get("handled"):
            return bool(trace.get("provider_call_entered"))
        return bool(trace.get("provider_call_entered", True))

    try:
        primary_avail = await inspect_subscription_availability(
            primary_admin_id, requested_model, ignore_custom_models=True
        )
        if not primary_avail.available:
            skip_keys = [primary_avail.cooldown_key] if primary_avail.cooldown_key else []
            pre_candidates = resolve_unattended_fallback_chain(
                primary_model=requested_model,
                allowed_pool=configured_order,
                skip_cooldown_keys=skip_keys,
                user_id=primary_admin_id,
                ignore_custom_models=True,
            )
            for cand_model in pre_candidates:
                if not is_verified_system_subscription_model(cand_model):
                    continue
                cand_avail = await inspect_subscription_availability(
                    primary_admin_id,
                    cand_model,
                    ignore_custom_models=True,
                    include_any_cooldown=True,
                )
                if cand_avail.available:
                    active_model = cand_model
                    break

        actual_model = active_model
        active_call_trace = {}
        result = await dalton_complete(
            user_id=primary_admin_id,
            system_prompt=payload.system_prompt,
            user_prompt=payload.user_prompt,
            model=active_model,
            response_schema=schema_model,
            slot="background",
            purpose=payload.purpose,
            timeout_s=payload.timeout_s,
            ignore_custom_models=True,
            skip_journal=True,
            enforce_cash_budget=True,
            journal_trace=active_call_trace,
        )
        _append_trace_call_records(active_call_trace)
        active_call_trace = None
        actual_model = result.model or active_model
        if result.ok:
            succeeded_result = result
        if result.status == "indeterminate":
            any_indeterminate = True
        if isinstance(result.usage, dict) and result.usage:
            accumulated_usage = dict(result.usage)
        total_cash += Decimal(str(result.cash_usd or 0))
        total_notional += Decimal(str(result.notional_usd or 0))

        if not result.ok and is_complete_result_quota_or_auth_trigger(result):
            if active_model != requested_model:
                active_avail = await inspect_subscription_availability(
                    primary_admin_id, active_model, ignore_custom_models=True
                )
            else:
                active_avail = primary_avail
            skip_keys = [active_avail.cooldown_key] if active_avail.cooldown_key else []
            tried = {active_model}
            remaining_pool = [m for m in configured_order if m not in tried]
            candidates = resolve_unattended_fallback_chain(
                primary_model=active_model,
                allowed_pool=remaining_pool,
                skip_cooldown_keys=skip_keys,
                user_id=primary_admin_id,
                ignore_custom_models=True,
            )
            for cand_model in candidates:
                if not is_verified_system_subscription_model(cand_model):
                    continue
                cand_avail = await inspect_subscription_availability(
                    primary_admin_id,
                    cand_model,
                    ignore_custom_models=True,
                    include_any_cooldown=True,
                )
                if not cand_avail.available:
                    continue
                actual_model = cand_model
                active_call_trace = {}
                cand_res = await dalton_complete(
                    user_id=primary_admin_id,
                    system_prompt=payload.system_prompt,
                    user_prompt=payload.user_prompt,
                    model=cand_model,
                    response_schema=schema_model,
                    slot="background",
                    purpose=payload.purpose,
                    timeout_s=payload.timeout_s,
                    ignore_custom_models=True,
                    skip_journal=True,
                    enforce_cash_budget=True,
                    journal_trace=active_call_trace,
                )
                _append_trace_call_records(active_call_trace)
                active_call_trace = None
                result = cand_res
                actual_model = cand_res.model or cand_model
                if cand_res.ok:
                    succeeded_result = cand_res
                if cand_res.status == "indeterminate":
                    any_indeterminate = True
                if isinstance(cand_res.usage, dict) and cand_res.usage:
                    accumulated_usage = (
                        _merge_attempt_usage(accumulated_usage, cand_res.usage)
                        if accumulated_usage
                        else dict(cand_res.usage)
                    )
                total_cash += Decimal(str(cand_res.cash_usd or 0))
                total_notional += Decimal(str(cand_res.notional_usd or 0))
                if cand_res.ok:
                    logger.info(
                        "[InternalLLM] Primary %s quota/auth failed; succeeded on whitelisted fallback %s",
                        requested_model,
                        cand_model,
                    )
                    break
                if not is_complete_result_quota_or_auth_trigger(cand_res):
                    break
    except asyncio.CancelledError:
        entered = _did_active_call_enter_provider(active_call_trace)
        if isinstance(active_call_trace, dict):
            _append_trace_call_records(active_call_trace)
            trace_usage = active_call_trace.get("usage")
            if isinstance(trace_usage, dict) and trace_usage:
                accumulated_usage = (
                    _merge_attempt_usage(accumulated_usage, trace_usage)
                    if accumulated_usage
                    else dict(trace_usage)
                )
            total_cash += Decimal(str(active_call_trace.get("cash_usd") or 0))
            total_notional += Decimal(str(active_call_trace.get("notional_usd") or 0))
        if succeeded_result is not None:
            await finalize_claimed_completion_journal(
                claimed_journal,
                succeeded_result,
                actual_model=actual_model,
                cancelled=True,
                provider_call_entered=True,
                force_indeterminate=True,
                accumulated_usage=accumulated_usage,
                total_cash_usd=total_cash,
                total_notional_usd=total_notional,
                call_records=accumulated_call_records or None,
            )
        else:
            await finalize_claimed_completion_journal(
                claimed_journal,
                None,
                actual_model=actual_model,
                cancelled=True,
                provider_call_entered=entered,
                force_indeterminate=any_indeterminate,
                accumulated_usage=accumulated_usage,
                total_cash_usd=total_cash,
                total_notional_usd=total_notional,
                call_records=accumulated_call_records or None,
            )
        raise
    except Exception as exc:
        entered = _did_active_call_enter_provider(active_call_trace)
        if isinstance(active_call_trace, dict):
            _append_trace_call_records(active_call_trace)
        if succeeded_result is not None:
            await finalize_claimed_completion_journal(
                claimed_journal,
                succeeded_result,
                actual_model=actual_model,
                provider_call_entered=True,
                force_indeterminate=True,
                accumulated_usage=accumulated_usage,
                total_cash_usd=total_cash,
                total_notional_usd=total_notional,
                call_records=accumulated_call_records or None,
            )
        else:
            await finalize_claimed_completion_journal(
                claimed_journal,
                None,
                actual_model=actual_model,
                unexpected_error=exc,
                provider_call_entered=entered,
                force_indeterminate=any_indeterminate,
                accumulated_usage=accumulated_usage,
                total_cash_usd=total_cash,
                total_notional_usd=total_notional,
                call_records=accumulated_call_records or None,
            )
        raise

    finalized = await finalize_claimed_completion_journal(
        claimed_journal,
        result,
        actual_model=actual_model,
        force_indeterminate=(any_indeterminate and not result.ok),
        accumulated_usage=accumulated_usage,
        total_cash_usd=total_cash,
        total_notional_usd=total_notional,
        call_records=accumulated_call_records or None,
    )
    if finalized is not None:
        result = finalized

    return _build_complete_response(result, fallback_model=requested_model)
