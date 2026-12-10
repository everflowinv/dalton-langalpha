"""Dalton local daily USD budget calculation, reconciliation, and read/write APIs (P0.8 §4, §9, §10, P0N.6, G1).

Hard rule: Only shared daily USD cap and optional task cap are supported.
Zero call count, retry count, or sub-pool limits.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from psycopg.rows import dict_row

from src.config.env import USD_TO_CREDITS_RATE
from src.dalton.budget.team_defaults import (
    read_team_new_member_daily_cap,
    write_team_new_member_daily_cap,
)
from src.dalton.database.budget import (
    _UNSET,
    _conservative_pricing_floor_usd,
    acquire_budget_advisory_lock,
    delete_task_cap,
    fetch_budget_config,
    fetch_day_reservations,
    fetch_journal_cash_today,
    fetch_today_token_usages,
    fetch_unreserved_usage_today,
    list_task_caps,
    reconcile_reservations_sql,
    upsert_budget_config,
    upsert_task_cap,
    verify_task_cap_scope_owner,
)
from src.dalton.database.llm_journal import (
    count_unknown_usage_in_row,
    fetch_journal_rows_in_window,
    is_pricing_failed_journal_row,
)
from src.dalton.llm.notional_pricing import (
    build_notional_price_index,
    calculate_notional_cost,
    extract_flat_rates_from_card,
    resolve_notional_card,
)
from src.dalton.llm.overlay import load_overlay_data
from src.dalton.settings import (
    get_dalton_settings,
    is_dalton_budget_gate_enabled,
    is_unattended_cash_fallback_enabled,
)
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)


def _local_day_bounds(
    tz_name: str,
    now_utc: datetime | None = None,
    budget_day: date | None = None,
) -> tuple[date, datetime, datetime, int]:
    """Return `(budget_day, day_start_utc, day_end_utc, seconds_until_midnight)` in `tz_name`."""
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("UTC")

    now = now_utc or datetime.now(timezone.utc)
    local_now = now.astimezone(tz)
    b_day = budget_day if budget_day is not None else local_now.date()
    local_start = datetime.combine(b_day, time.min, tzinfo=tz)
    local_end = datetime.combine(b_day + timedelta(days=1), time.min, tzinfo=tz)
    retry_after = max(1, int((local_end - local_now).total_seconds()))
    return (
        b_day,
        local_start.astimezone(timezone.utc),
        local_end.astimezone(timezone.utc),
        retry_after,
    )


def _extract_rates_from_card(np: dict[str, Any]) -> dict[str, float]:
    return extract_flat_rates_from_card(np)


def _notional_price_index() -> dict[str, dict[str, Any]]:
    """Build `{model_key_or_ref: normalized_notional_card}` for subscription/OAuth models."""
    return build_notional_price_index(overlay_loader=load_overlay_data)


def _is_subscription_model(
    model_name: str,
    billing_type: str = "",
    *,
    pricing_model_id: str | None = None,
    pricing_provider: str | None = None,
    cost: Any = None,
    notional_cost: Any = None,
) -> bool:
    """Return True when `model_name`, `billing_type`, or stamped identity denotes a subscription/OAuth model."""
    from src.dalton.services.team_model_catalog.billing import resolve_model_billing

    is_sub = (
        resolve_model_billing(
            model_key=model_name,
            provider=pricing_provider,
            model_id=pricing_model_id,
            billing_type=billing_type,
        )
        == "subscription"
    )
    if is_sub and billing_type != "oauth":
        if (
            cost is not None
            and notional_cost is not None
            and Decimal(str(cost or "0")) > Decimal("0")
            and Decimal(str(notional_cost)) == Decimal("0")
        ):
            return False
    return is_sub


def _call_pricing_failed(call: dict[str, Any], token_usage: dict[str, Any]) -> bool:
    """Return True when a `per_call_costs` entry represents a cash pricing lookup failure."""
    if call.get("pricing_failed") is True:
        return True
    if token_usage.get("pricing_failed") is True:
        # When per-call `pricing_failed` flags are present on this row, trust them
        # instead of retroactively flagging succeeded calls that share the same model name.
        per_call = token_usage.get("per_call_costs")
        if isinstance(per_call, list) and any(
            isinstance(c, dict) and c.get("pricing_failed") is True for c in per_call
        ):
            return False
        if (
            str(call.get("billing_type") or "platform") == "oauth"
            or Decimal(str(call.get("cost") or "0")) > Decimal("0")
        ):
            return False
        failed_models = token_usage.get("pricing_failed_models")
        if isinstance(failed_models, list) and failed_models:
            return str(call.get("model_name") or "") in failed_models
        return True
    return False


def compute_subscription_notional_usd(token_usage_rows: list[dict[str, Any]]) -> Decimal:
    """Estimate nominal USD consumed today by subscription (`pricing_type=='subscription'`) and OAuth models."""
    idx = _notional_price_index()
    total = Decimal("0")
    for row in token_usage_rows:
        tu = row.get("token_usage")
        if not isinstance(tu, dict):
            continue
        per_call = tu.get("per_call_costs")
        if isinstance(per_call, list) and per_call:
            for c in per_call:
                if not isinstance(c, dict):
                    continue
                if _call_pricing_failed(c, tu):
                    continue
                m_name = str(c.get("model_name") or "unknown")
                b_type = str(c.get("billing_type") or "platform")
                stamped_id = c.get("pricing_model_id")
                stamped_provider = c.get("pricing_provider")
                if not _is_subscription_model(
                    m_name,
                    b_type,
                    pricing_model_id=stamped_id,
                    pricing_provider=stamped_provider,
                    cost=c.get("cost"),
                    notional_cost=c.get("notional_cost"),
                ):
                    continue
                if "notional_cost" in c and c["notional_cost"] is not None:
                    total += Decimal(str(c["notional_cost"]))
                    continue
                cost_dec = Decimal(str(c.get("cost") or "0"))
                if cost_dec > Decimal("0"):
                    total += cost_dec
                    continue
                card = resolve_notional_card(
                    m_name,
                    pricing_model_id=stamped_id,
                    pricing_provider=stamped_provider,
                    index=idx,
                )
                if card is not None:
                    usd, _ = calculate_notional_cost(
                        card,
                        input_tokens=int(c.get("input_tokens") or 0),
                        output_tokens=int(c.get("output_tokens") or 0),
                        cached_tokens=int(c.get("cached_tokens") or 0),
                    )
                    total += Decimal(str(usd))
            continue

        by_model = tu.get("by_model")
        if not isinstance(by_model, dict):
            continue
        failed_models = (
            set(tu.get("pricing_failed_models") or [])
            if tu.get("pricing_failed") is True
            and isinstance(tu.get("pricing_failed_models"), list)
            else set()
        )
        for model_name, stats in by_model.items():
            if not isinstance(stats, dict):
                continue
            m_name = str(model_name)
            if tu.get("pricing_failed") is True and (
                (failed_models and m_name in failed_models)
                or (not failed_models and float(stats.get("total_cost") or 0.0) == 0.0)
            ):
                continue
            rates_list = stats.get("rates") or []
            has_oauth_rate = any(
                isinstance(r, dict) and r.get("billing_type") == "oauth"
                for r in rates_list
            )
            is_sub = _is_subscription_model(m_name, "oauth" if has_oauth_rate else "")
            if (
                "notional_cost" in stats
                and stats["notional_cost"] is not None
                and (is_sub or Decimal(str(stats["notional_cost"])) > Decimal("0"))
            ):
                total += Decimal(str(stats["notional_cost"]))
                continue
            if has_oauth_rate and stats.get("total_cost"):
                total += Decimal(str(stats["total_cost"]))
                continue

            card = resolve_notional_card(m_name, index=idx)
            if card is not None and (is_sub or float(stats.get("total_cost") or 0.0) == 0.0):
                in_tok = int(stats.get("input_tokens") or 0)
                out_tok = int(stats.get("output_tokens") or 0)
                cached_tok = int(stats.get("cached_tokens") or 0)
                call_count = int(stats.get("call_count") or 1)
                usd, _ = calculate_notional_cost(
                    card,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cached_tokens=cached_tok,
                    legacy_aggregate_call_count=call_count,
                )
                total += Decimal(str(usd))
            elif is_sub and stats.get("total_cost"):
                total += Decimal(str(stats["total_cost"]))
    return total.quantize(Decimal("0.000001"))


def _resolve_provider_for_model(
    model_name: str,
    billing_type: str = "platform",
    *,
    pricing_model_id: str | None = None,
    pricing_provider: str | None = None,
) -> str:
    if pricing_provider:
        return str(pricing_provider)
    if pricing_model_id:
        resolved = _resolve_provider_for_model(str(pricing_model_id), billing_type)
        if resolved != "unknown" and (
            billing_type != "oauth"
            or resolved == "z-ai-cn-coding"
            or resolved.endswith("-oauth")
        ):
            return resolved
    if model_name.startswith("grok-") and model_name.endswith("-oauth"):
        return "xai-oauth"
    try:
        from src.llms.pricing_utils import detect_provider_for_model

        prov = detect_provider_for_model(model_name, billing_type=billing_type)
        if prov:
            return str(prov)
    except Exception:
        pass
    if model_name.endswith("-oauth"):
        if model_name.startswith("claude-"):
            return "claude-oauth"
        if model_name.startswith("gpt-"):
            return "codex-oauth"
        if model_name.startswith("gemini-"):
            return "antigravity-oauth"
        if model_name.startswith("muse-"):
            return "muse-oauth"
        if model_name.startswith("grok-"):
            return "xai-oauth"
    if model_name.startswith("glm-") and model_name.endswith("-plan"):
        return "z-ai-cn-coding"
    if model_name.startswith("grok-"):
        return "xai"
    if model_name.startswith("deepseek-"):
        return "deepseek"
    return "unknown"


def compute_provider_breakdown(
    token_usage_rows: list[dict[str, Any]],
    journal_rows: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Aggregate today's `cash_usd`, `notional_usd`, and `calls` by provider (P0N.6)."""
    idx = _notional_price_index()
    buckets: dict[str, dict[str, Any]] = {}

    def _ensure(prov: str) -> dict[str, Any]:
        if prov not in buckets:
            buckets[prov] = {
                "cash_usd": Decimal("0"),
                "notional_usd": Decimal("0"),
                "calls": 0,
                "unknown_usage_calls": 0,
                "pricing_failed_calls": 0,
                "pricing_failed_models": [],
            }
        return buckets[prov]

    def _note_pricing_failed_model(bucket: dict[str, Any], name: str) -> None:
        if name and name not in bucket["pricing_failed_models"]:
            bucket["pricing_failed_models"].append(name)

    for row in token_usage_rows:
        tu = row.get("token_usage")
        if not isinstance(tu, dict):
            continue
        per_call = tu.get("per_call_costs")
        if isinstance(per_call, list) and per_call:
            for c in per_call:
                if not isinstance(c, dict):
                    continue
                m_name = str(c.get("model_name") or "unknown")
                b_type = str(c.get("billing_type") or "platform")
                stamped_id = c.get("pricing_model_id")
                stamped_provider = c.get("pricing_provider")
                is_pricing_failed = _call_pricing_failed(c, tu)
                is_sub = (
                    False
                    if is_pricing_failed
                    else _is_subscription_model(
                        m_name,
                        b_type,
                        pricing_model_id=stamped_id,
                        pricing_provider=stamped_provider,
                        cost=c.get("cost"),
                        notional_cost=c.get("notional_cost"),
                    )
                )
                prov = _resolve_provider_for_model(
                    m_name,
                    "oauth" if is_sub else b_type,
                    pricing_model_id=stamped_id,
                    pricing_provider=stamped_provider,
                )
                b = _ensure(prov)
                b["calls"] += 1
                cost_dec = Decimal(str(c.get("cost") or "0"))
                if is_pricing_failed:
                    b["pricing_failed_calls"] += 1
                    b["unknown_usage_calls"] += 1
                    _note_pricing_failed_model(b, m_name)
                    # Do not count a pricing-failed call below the conservative floor.
                    b["cash_usd"] += max(cost_dec, _conservative_pricing_floor_usd())
                elif is_sub:
                    if "notional_cost" in c and c["notional_cost"] is not None:
                        b["notional_usd"] += Decimal(str(c["notional_cost"]))
                    elif cost_dec > Decimal("0"):
                        b["notional_usd"] += cost_dec
                    else:
                        card = resolve_notional_card(
                            m_name,
                            pricing_model_id=stamped_id,
                            pricing_provider=stamped_provider,
                            index=idx,
                        )
                        if card is not None:
                            in_tok = int(c.get("input_tokens") or 0)
                            out_tok = int(c.get("output_tokens") or 0)
                            cached_tok = int(c.get("cached_tokens") or 0)
                            est, _ = calculate_notional_cost(
                                card,
                                input_tokens=in_tok,
                                output_tokens=out_tok,
                                cached_tokens=cached_tok,
                            )
                            b["notional_usd"] += Decimal(str(est))
                else:
                    b["cash_usd"] += cost_dec

    for j in journal_rows or []:
        if not isinstance(j, dict):
            continue
        cash_val = Decimal(str(j.get("cash_usd") or "0"))
        notional_val = Decimal(str(j.get("notional_usd") or "0"))
        unknown_cnt = count_unknown_usage_in_row(j)
        j_usage = j.get("usage") if isinstance(j.get("usage"), dict) else {}
        j_pricing_failed = is_pricing_failed_journal_row(j)
        if (
            j.get("state") not in ("done", "indeterminate")
            and cash_val <= Decimal("0")
            and notional_val <= Decimal("0")
            and unknown_cnt <= 0
            and not j_pricing_failed
        ):
            continue
        m_name = str(j.get("model_key") or "unknown")
        b_type = str(j.get("billing_type") or "platform")
        j_prov = str(j.get("provider") or j_usage.get("pricing_provider") or "") or None
        j_pid = str(j_usage.get("pricing_model_id") or "") or None
        is_sub = (
            False
            if j_pricing_failed
            else _is_subscription_model(
                m_name,
                b_type,
                pricing_model_id=j_pid,
                pricing_provider=j_prov,
                cost=cash_val,
                notional_cost=notional_val if "notional_usd" in j else None,
            )
        )
        prov = _resolve_provider_for_model(
            m_name,
            "oauth" if is_sub else b_type,
            pricing_model_id=j_pid,
            pricing_provider=j_prov,
        )
        b = _ensure(prov)
        b["calls"] += 1
        if unknown_cnt > 0:
            b["unknown_usage_calls"] += unknown_cnt
        if j_pricing_failed:
            b["pricing_failed_calls"] += 1
            if unknown_cnt <= 0:
                b["unknown_usage_calls"] += 1
            failed_list = j_usage.get("pricing_failed_models")
            if isinstance(failed_list, list) and failed_list:
                for fm in failed_list:
                    _note_pricing_failed_model(b, str(fm))
            else:
                _note_pricing_failed_model(b, m_name)
            b["cash_usd"] += max(cash_val, _conservative_pricing_floor_usd())
        elif is_sub:
            b["notional_usd"] += notional_val if notional_val > Decimal("0") else cash_val
        else:
            b["cash_usd"] += cash_val
            b["notional_usd"] += notional_val

    out: dict[str, dict[str, Any]] = {}
    for prov, vals in sorted(buckets.items()):
        entry: dict[str, Any] = {
            "cash_usd": float(vals["cash_usd"].quantize(Decimal("0.000001"))),
            "notional_usd": float(vals["notional_usd"].quantize(Decimal("0.000001"))),
            "calls": int(vals["calls"]),
        }
        if vals["unknown_usage_calls"] > 0:
            entry["unknown_usage_calls"] = int(vals["unknown_usage_calls"])
        if vals["pricing_failed_calls"] > 0:
            entry["pricing_failed"] = True
            entry["pricing_failed_calls"] = int(vals["pricing_failed_calls"])
            entry["pricing_failed_models"] = list(vals["pricing_failed_models"])
        out[prov] = entry
    return out


def default_unattended_cash_daily_cap_usd(user_id: str) -> Decimal:
    """Return deployment default unattended cash fallback daily cap USD for ``user_id``."""
    from src.dalton.company_identity import is_company_system_user

    settings = get_dalton_settings().budget
    if is_company_system_user(user_id):
        return Decimal(str(settings.company_unattended_cash_daily_cap_usd))
    return Decimal(str(settings.unattended_cash_daily_cap_usd))


async def resolve_user_budget_config(conn: Any, user_id: str) -> dict[str, Any]:
    """Read user budget config from DB, falling back to `dalton.yaml`.

    Without a DB row the new-member default applies: the team value saved on the budget
    page, else `default_daily_cap_usd`. If neither is set, `daily_cap_usd` is 0 (fail-closed)
    and `configured` is False.
    """
    row = await fetch_budget_config(conn, user_id)
    dalton_settings = get_dalton_settings()
    settings = dalton_settings.budget
    # The budget day follows the deployment timezone; the per-user DB column is not read.
    deployment_tz = str(dalton_settings.timezone)
    default_ucash_cap = default_unattended_cash_daily_cap_usd(user_id)
    if row is not None:
        raw_ucash = row.get("unattended_cash_daily_cap_usd")
        return {
            "user_id": user_id,
            "daily_cap_usd": Decimal(str(row["daily_cap_usd"])),
            "default_task_cap_usd": (
                Decimal(str(row["default_task_cap_usd"]))
                if row.get("default_task_cap_usd") is not None
                else (
                    Decimal(str(settings.default_task_cap_usd))
                    if settings.default_task_cap_usd is not None
                    else None
                )
            ),
            "unattended_cash_daily_cap_usd": (
                Decimal(str(raw_ucash)) if raw_ucash is not None else default_ucash_cap
            ),
            "timezone": deployment_tz,
            "configured": True,
        }

    default_daily_cap = await read_team_new_member_daily_cap(conn)
    if default_daily_cap is None and settings.default_daily_cap_usd is not None:
        default_daily_cap = Decimal(str(settings.default_daily_cap_usd))
    if default_daily_cap is not None:
        return {
            "user_id": user_id,
            "daily_cap_usd": default_daily_cap,
            "default_task_cap_usd": (
                Decimal(str(settings.default_task_cap_usd))
                if settings.default_task_cap_usd is not None
                else None
            ),
            "unattended_cash_daily_cap_usd": default_ucash_cap,
            "timezone": deployment_tz,
            "configured": True,
        }

    return {
        "user_id": user_id,
        "daily_cap_usd": Decimal("0"),
        "default_task_cap_usd": (
            Decimal(str(settings.default_task_cap_usd))
            if settings.default_task_cap_usd is not None
            else None
        ),
        "unattended_cash_daily_cap_usd": default_ucash_cap,
        "timezone": deployment_tz,
        "configured": False,
    }


async def reconcile_and_summarize_day(
    conn: Any,
    user_id: str,
    now_utc: datetime | None = None,
    budget_day: date | None = None,
) -> dict[str, Any]:
    """Run lazy reconciliation inside caller's transaction and return full day summary."""
    cfg = await resolve_user_budget_config(conn, user_id)
    b_day, day_start_utc, day_end_utc, retry_after = _local_day_bounds(
        cfg["timezone"], now_utc=now_utc, budget_day=budget_day
    )
    await acquire_budget_advisory_lock(conn, user_id, b_day)

    rate = Decimal(str(USD_TO_CREDITS_RATE))
    await reconcile_reservations_sql(conn, user_id, rate)

    rows = await fetch_day_reservations(conn, user_id, b_day, rate)
    unreserved_usage_usd = await fetch_unreserved_usage_today(
        conn, user_id, day_start_utc, day_end_utc, rate
    )
    journal_cash_usd = await fetch_journal_cash_today(
        conn, day_start_utc, day_end_utc, user_id=user_id
    )
    unreserved_usd = unreserved_usage_usd + journal_cash_usd

    tu_rows = await fetch_today_token_usages(conn, user_id, day_start_utc, day_end_utc)
    journal_rows = await fetch_journal_rows_in_window(
        day_start_utc, day_end_utc, user_id=user_id, conn=conn
    )
    journal_notional_usd = sum(
        (
            Decimal(str(j.get("notional_usd") or "0"))
            for j in journal_rows
            if isinstance(j, dict)
            and not is_pricing_failed_journal_row(j)
            and (
                j.get("state") in ("done", "indeterminate")
                or Decimal(str(j.get("notional_usd") or "0")) > Decimal("0")
            )
        ),
        Decimal("0"),
    )
    sub_notional_usd = compute_subscription_notional_usd(tu_rows) + journal_notional_usd
    by_provider = compute_provider_breakdown(tu_rows, journal_rows)

    journal_unknown_usage_rows = [
        j for j in journal_rows if isinstance(j, dict) and count_unknown_usage_in_row(j) > 0
    ]
    journal_unknown_usage_count = sum(
        count_unknown_usage_in_row(j) for j in journal_unknown_usage_rows
    )
    journal_unknown_usage_cash_count = sum(
        count_unknown_usage_in_row(j)
        for j in journal_unknown_usage_rows
        if not _is_subscription_model(
            str(j.get("model_key") or "unknown"),
            str(j.get("billing_type") or "platform"),
            pricing_provider=str(j.get("provider") or "") or None,
        )
    )
    journal_unknown_usage_calls = [
        {
            "invocation_id": str(j.get("invocation_id") or ""),
            "model_key": str(j.get("model_key") or ""),
            "provider": j.get("provider"),
            "billing_type": str(j.get("billing_type") or "platform"),
            "error_kind": j.get("error_kind"),
            "attempt": int(j.get("attempt") or 1),
            "cash_usd": float(Decimal(str(j.get("cash_usd") or "0"))),
        }
        for j in journal_unknown_usage_rows[:20]
    ]

    settled_usd = Decimal("0")
    open_reserved_usd = Decimal("0")
    expired_conservative_usd = Decimal("0")
    unattended_fallback_spent_usd = Decimal("0")
    runs_out: list[dict[str, Any]] = []

    for r in rows:
        state = str(r["state"])
        charge = Decimal(str(r["charge_usd"] or "0"))
        is_ufb = bool(r.get("is_unattended_fallback"))
        if is_ufb:
            unattended_fallback_spent_usd += charge
        if state == "settled":
            settled_usd += charge
        elif state == "expired":
            expired_conservative_usd += charge
        else:
            open_reserved_usd += charge

        if len(runs_out) < 20:
            created = r.get("created_at")
            runs_out.append(
                {
                    "run_ref": str(r["run_ref"]),
                    "thread_id": str(r["thread_id"]) if r.get("thread_id") else None,
                    "workspace_id": str(r["workspace_id"]) if r.get("workspace_id") else None,
                    "state": state,
                    "is_unattended_fallback": is_ufb,
                    "reserved_usd": float(Decimal(str(r["reserved_usd"]))),
                    "observed_usd": float(Decimal(str(r["observed_usd"]))),
                    "charge_usd": float(charge),
                    "created_at": created.isoformat() if hasattr(created, "isoformat") else str(created),
                }
            )

    spent_usd = settled_usd + open_reserved_usd + expired_conservative_usd + unreserved_usd
    cap_usd = cfg["daily_cap_usd"]
    remaining_usd = max(Decimal("0"), cap_usd - spent_usd)
    raw_ucash_cap = cfg.get("unattended_cash_daily_cap_usd")
    unattended_cash_cap_usd = (
        Decimal(str(raw_ucash_cap))
        if raw_ucash_cap is not None
        else default_unattended_cash_daily_cap_usd(user_id)
    )
    unattended_cash_remaining_usd = max(
        Decimal("0"), unattended_cash_cap_usd - unattended_fallback_spent_usd
    )

    return {
        "day": b_day.isoformat(),
        "timezone": cfg["timezone"],
        "configured": cfg["configured"],
        "budget_gate_enabled": bool(is_dalton_budget_gate_enabled()),
        "cap_usd": float(cap_usd),
        "default_task_cap_usd": (
            float(cfg["default_task_cap_usd"])
            if cfg["default_task_cap_usd"] is not None
            else None
        ),
        "unattended_cash_daily_cap_usd": float(unattended_cash_cap_usd),
        "unattended_fallback_spent_usd": float(unattended_fallback_spent_usd),
        "unattended_cash_remaining_usd": float(unattended_cash_remaining_usd),
        "settled_usd": float(settled_usd),
        "open_reserved_usd": float(open_reserved_usd),
        "expired_conservative_usd": float(expired_conservative_usd),
        "unreserved_usage_usd": float(unreserved_usd),
        "journal_cash_usd": float(journal_cash_usd),
        "journal_unknown_usage_count": journal_unknown_usage_count,
        "journal_unknown_usage_cash_count": journal_unknown_usage_cash_count,
        "journal_unknown_usage_calls": journal_unknown_usage_calls,
        "spent_usd": float(spent_usd),
        "remaining_usd": float(remaining_usd),
        "subscription_notional_usd": float(sub_notional_usd),
        "by_provider": by_provider,
        "retry_after_seconds": retry_after,
        "runs": runs_out,
        "_raw_rows": rows,
        "_decimals": {
            "cap_usd": cap_usd,
            "unattended_cash_cap_usd": unattended_cash_cap_usd,
            "unattended_fallback_spent_usd": unattended_fallback_spent_usd,
            "unattended_cash_remaining_usd": unattended_cash_remaining_usd,
            "settled_usd": settled_usd,
            "open_reserved_usd": open_reserved_usd,
            "expired_conservative_usd": expired_conservative_usd,
            "unreserved_usage_usd": unreserved_usd,
            "journal_cash_usd": journal_cash_usd,
            "spent_usd": spent_usd,
            "remaining_usd": remaining_usd,
        },
    }


async def get_budget_today(*, user_id: str) -> dict[str, Any]:
    """Public read function (P0.8 §10): reconcile and return today's budget state.

    Used by `/api/v1/dalton/budget/today`, PK preflight, Research Director, and PS automations.
    """
    if not user_id or not str(user_id).strip():
        raise ValueError("user_id is required")
    user_id = str(user_id).strip()
    async with get_db_connection() as conn:
        async with conn.transaction():
            summary = await reconcile_and_summarize_day(conn, user_id)
            summary.pop("_raw_rows", None)
            summary.pop("_decimals", None)
            return summary


async def get_run_charge_usd(run_ref: str) -> Decimal | None:
    """Public read function (P0.8 §10): return current `charge(r)` in USD for `run_ref`, or None."""
    rate = Decimal(str(USD_TO_CREDITS_RATE))
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT
                    r.state,
                    r.reserved_usd,
                    r.observed_usd,
                    r.settled_usd,
                    COALESCE(
                        SUM(dalton_cash_usd(cu.token_usage::jsonb, cu.total_credits, cu.infrastructure_credits, %s)),
                        0
                    ) AS usage_usd
                FROM dalton_budget_reservations r
                LEFT JOIN conversation_usages cu
                    ON cu.conversation_response_id = r.run_ref
                WHERE r.run_ref = %s
                GROUP BY r.reservation_id
                """,
                (rate, run_ref),
            )
            row = await cur.fetchone()
            if not row:
                return None
            state = str(row["state"])
            usage_usd = Decimal(str(row["usage_usd"] or "0"))
            reserved_usd = Decimal(str(row["reserved_usd"] or "0"))
            observed_usd = Decimal(str(row["observed_usd"] or "0"))
            settled_usd = (
                Decimal(str(row["settled_usd"]))
                if row.get("settled_usd") is not None
                else None
            )
            if state == "settled":
                return settled_usd if settled_usd is not None else usage_usd
            if state == "expired":
                return (
                    settled_usd
                    if settled_usd is not None
                    else max(reserved_usd, observed_usd, usage_usd)
                )
            return max(reserved_usd, observed_usd, usage_usd)


async def get_run_actual_cash_usd(run_ref: str) -> Decimal | None:
    """Return actual billed cash USD for ``run_ref`` (settling its reservation first if ready).

    Unlike ``get_run_charge_usd`` (which returns the conservative reservation ceiling
    for open/released rows), this helper never reports unconsumed ``reserved_usd`` as
    actual spend in user-facing summaries.
    """
    rate = Decimal(str(USD_TO_CREDITS_RATE))
    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT user_id, budget_day, state
                    FROM dalton_budget_reservations
                    WHERE run_ref = %s
                    """,
                    (run_ref,),
                )
                res_meta = await cur.fetchone()
            if res_meta and str(res_meta.get("state") or "") in ("open", "released"):
                res_uid = str(res_meta.get("user_id") or "").strip()
                res_day = res_meta.get("budget_day")
                if res_uid:
                    if isinstance(res_day, date):
                        await acquire_budget_advisory_lock(conn, res_uid, res_day)
                    await reconcile_reservations_sql(conn, res_uid, rate)

            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT
                        r.state,
                        r.settled_usd,
                        r.settle_source,
                        COUNT(cu.conversation_usage_id) AS usage_rows,
                        COALESCE(
                            SUM(dalton_cash_usd(cu.token_usage::jsonb, cu.total_credits, cu.infrastructure_credits, %s)),
                            0
                        ) AS usage_usd
                    FROM dalton_budget_reservations r
                    LEFT JOIN conversation_usages cu
                        ON cu.conversation_response_id = r.run_ref
                    WHERE r.run_ref = %s
                    GROUP BY r.reservation_id
                    """,
                    (rate, run_ref),
                )
                row = await cur.fetchone()
                if row is not None:
                    state = str(row.get("state") or "")
                    settle_source = str(row.get("settle_source") or "")
                    settled_usd = (
                        Decimal(str(row["settled_usd"]))
                        if row.get("settled_usd") is not None
                        else None
                    )
                    usage_rows = int(row.get("usage_rows") or 0)
                    usage_usd = Decimal(str(row.get("usage_usd") or "0"))
                    if state == "settled" and settle_source == "usage" and settled_usd is not None:
                        return settled_usd
                    if usage_rows > 0:
                        return usage_usd
                    return None

                await cur.execute(
                    """
                    SELECT
                        COUNT(conversation_usage_id) AS usage_rows,
                        COALESCE(
                            SUM(dalton_cash_usd(token_usage::jsonb, total_credits, infrastructure_credits, %s)),
                            0
                        ) AS usage_usd
                    FROM conversation_usages
                    WHERE conversation_response_id = %s
                    """,
                    (rate, run_ref),
                )
                u_row = await cur.fetchone()
                if u_row and int(u_row.get("usage_rows") or 0) > 0:
                    return Decimal(str(u_row.get("usage_usd") or "0"))
                return None


async def get_budget_settings(
    user_id: str,
    *,
    include_company: bool = False,
) -> dict[str, Any]:
    """Return `{daily_cap_usd, default_task_cap_usd, unattended_cash_daily_cap_usd, timezone, configured, budget_gate_enabled, task_caps: [...]}`."""
    from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID

    async with get_db_connection() as conn:
        cfg = await resolve_user_budget_config(conn, user_id)
        tcaps = await list_task_caps(conn, user_id)
        company_ucash: float | None = None
        new_member_cap: Decimal | None = None
        if include_company:
            company_cfg = await resolve_user_budget_config(conn, COMPANY_SYSTEM_USER_ID)
            company_ucash = float(company_cfg["unattended_cash_daily_cap_usd"])
            new_member_cap = await read_team_new_member_daily_cap(conn)
            yaml_default = get_dalton_settings().budget.default_daily_cap_usd
            if new_member_cap is None and yaml_default is not None:
                new_member_cap = Decimal(str(yaml_default))
        out: dict[str, Any] = {
            "daily_cap_usd": float(cfg["daily_cap_usd"]) if cfg["configured"] else None,
            "default_task_cap_usd": (
                float(cfg["default_task_cap_usd"])
                if cfg["default_task_cap_usd"] is not None
                else None
            ),
            "unattended_cash_daily_cap_usd": float(cfg["unattended_cash_daily_cap_usd"]),
            "unattended_cash_fallback_enabled": bool(is_unattended_cash_fallback_enabled()),
            "timezone": cfg["timezone"],
            "configured": cfg["configured"],
            "budget_gate_enabled": bool(is_dalton_budget_gate_enabled()),
            "task_caps": [
                {
                    "scope_kind": r["scope_kind"],
                    "scope_id": str(r["scope_id"]),
                    "scope_name": r.get("scope_name") or str(r["scope_id"]),
                    "cap_usd": float(Decimal(str(r["cap_usd"]))),
                    "updated_at": (
                        r["updated_at"].isoformat()
                        if hasattr(r.get("updated_at"), "isoformat")
                        else str(r.get("updated_at"))
                    ),
                }
                for r in tcaps
            ],
        }
        if include_company:
            out["company_unattended_cash_daily_cap_usd"] = company_ucash
            out["new_member_daily_cap_usd"] = (
                float(new_member_cap) if new_member_cap is not None else None
            )
        return out


async def update_unattended_cash_daily_cap(
    subject_id: str,
    cap_usd: float | Decimal | None,
) -> dict[str, Any]:
    """Update only ``unattended_cash_daily_cap_usd`` for ``subject_id`` (preserving other budget fields)."""
    ucash_dec: Decimal | None
    if cap_usd is None:
        ucash_dec = None
    else:
        ucash_dec = Decimal(str(cap_usd))
        if ucash_dec.is_nan() or ucash_dec.is_infinite() or ucash_dec < 0:
            raise ValueError("unattended_cash_daily_cap_usd must be >= 0")
    async with get_db_connection() as conn:
        cfg = await resolve_user_budget_config(conn, subject_id)
    await upsert_budget_config(
        subject_id,
        cfg["daily_cap_usd"],
        cfg["default_task_cap_usd"],
        cfg["timezone"],
        unattended_cash_daily_cap_usd=ucash_dec,
    )
    return await get_budget_settings(subject_id)


async def save_budget_settings(
    user_id: str,
    *,
    daily_cap_usd: Any = _UNSET,
    default_task_cap_usd: Any = _UNSET,
    unattended_cash_daily_cap_usd: Any = _UNSET,
    company_unattended_cash_daily_cap_usd: Any = _UNSET,
    new_member_daily_cap_usd: Any = _UNSET,
    include_company: bool = False,
) -> dict[str, Any]:
    """Save the fields that were sent; an omitted field keeps its value.

    The caller's own budget row is written only when one of its fields is sent, so
    an admin who changes only a team value does not get a personal row.
    """
    from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID

    cap_dec: Decimal | None = None
    if daily_cap_usd is not _UNSET:
        cap_dec = Decimal(str(daily_cap_usd))
        if cap_dec < 0:
            raise ValueError("daily_cap_usd must be >= 0")
    task_dec: Any = _UNSET
    if default_task_cap_usd is not _UNSET:
        task_dec = (
            Decimal(str(default_task_cap_usd))
            if default_task_cap_usd is not None
            else None
        )
        if task_dec is not None and task_dec <= 0:
            raise ValueError("default_task_cap_usd must be > 0 when set")

    ucash_arg: Any = _UNSET
    if unattended_cash_daily_cap_usd is not _UNSET:
        if unattended_cash_daily_cap_usd is None:
            ucash_arg = None
        else:
            ucash_dec = Decimal(str(unattended_cash_daily_cap_usd))
            if ucash_dec.is_nan() or ucash_dec.is_infinite() or ucash_dec < 0:
                raise ValueError("unattended_cash_daily_cap_usd must be >= 0")
            ucash_arg = ucash_dec

    # The team value goes first: it checks its value and the encryption key, so a
    # refused save leaves the other fields untouched.
    if new_member_daily_cap_usd is not _UNSET:
        await write_team_new_member_daily_cap(
            new_member_daily_cap_usd, actor_user_id=user_id
        )
    if cap_dec is not None or task_dec is not _UNSET or ucash_arg is not _UNSET:
        if cap_dec is None or task_dec is _UNSET:
            async with get_db_connection() as conn:
                current = await resolve_user_budget_config(conn, user_id)
            if cap_dec is None:
                cap_dec = current["daily_cap_usd"]
            if task_dec is _UNSET:
                task_dec = current["default_task_cap_usd"]
        await upsert_budget_config(
            user_id,
            cap_dec,
            task_dec,
            str(get_dalton_settings().timezone),
            unattended_cash_daily_cap_usd=ucash_arg,
        )
    if company_unattended_cash_daily_cap_usd is not _UNSET:
        await update_unattended_cash_daily_cap(
            COMPANY_SYSTEM_USER_ID,
            company_unattended_cash_daily_cap_usd,
        )
    return await get_budget_settings(
        user_id,
        include_company=include_company
        or company_unattended_cash_daily_cap_usd is not _UNSET
        or new_member_daily_cap_usd is not _UNSET,
    )


async def put_scoped_task_cap(
    user_id: str,
    scope_kind: str,
    scope_id: str,
    cap_usd: float | Decimal,
) -> dict[str, Any]:
    if scope_kind not in ("workspace", "thread"):
        raise ValueError("scope_kind must be 'workspace' or 'thread'")
    cap_dec = Decimal(str(cap_usd))
    if cap_dec <= 0:
        raise ValueError("cap_usd must be > 0")
    if not await verify_task_cap_scope_owner(user_id, scope_kind, scope_id):
        raise ValueError(f"{scope_kind} {scope_id} does not belong to user {user_id}")
    row = await upsert_task_cap(user_id, scope_kind, scope_id, cap_dec)
    return {
        "scope_kind": row["scope_kind"],
        "scope_id": str(row["scope_id"]),
        "cap_usd": float(Decimal(str(row["cap_usd"]))),
    }


async def remove_scoped_task_cap(user_id: str, scope_kind: str, scope_id: str) -> bool:
    return await delete_task_cap(user_id, scope_kind, scope_id)
