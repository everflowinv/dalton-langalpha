"""LocalBudgetPort compatible with `PlatformCreditGatePort` and `FakePort` (P0.8 §5, P0N.6, G1)."""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Optional

from psycopg.rows import dict_row

from src.config.env import USD_TO_CREDITS_RATE
from src.dalton.budget.service import (
    _local_day_bounds,
    reconcile_and_summarize_day,
    resolve_user_budget_config,
)
from src.dalton.database.budget import (
    lookup_run_context,
    release_reservation,
    resolve_effective_task_cap,
)
from src.dalton.settings import get_dalton_settings
from src.ptc_agent.agent.middleware.credit_gate import LeaseVerdict
from src.server.database.pool import get_db_connection
from src.server.database.runs import credit_ledger

logger = logging.getLogger(__name__)


def format_daily_budget_exhausted_message(
    cap_usd: Decimal,
    settled_usd: Decimal,
    open_reserved_usd: Decimal,
    configured: bool = True,
) -> str:
    if not configured and cap_usd <= 0:
        return (
            "未设置日预算（当前按 $0.00 拒绝）。"
            "请前往 设置 → 用量与预算 填写每日美元上限后再发起研究任务。"
        )
    return (
        f"今日预算 ${cap_usd:.2f} 已用完（已结算 ${settled_usd:.2f}，"
        f"未结算预留 ${open_reserved_usd:.2f}）。"
        "订阅模型不占现金额度，但本轮的子智能体和后台任务使用现金模型。"
        "可在 设置 → 用量与预算 调高额度，或等北京时间 00:00 重置。"
    )


def format_task_cap_exhausted_message(task_cap_usd: Decimal, used_usd: Decimal) -> str:
    return (
        f"本任务预算 ${task_cap_usd:.2f} 已用完（已用 ${used_usd:.2f}）。"
        "确认继续请点“继续”，将按新任务重新计额。"
    )


def format_unattended_cash_cap_exhausted_message(
    cap_usd: Decimal,
    used_usd: Decimal,
) -> str:
    if cap_usd <= 0:
        return (
            "无人值守现金保底每日上限已设为 $0.00（已停用保底）。"
            "可在 设置 → 用量与预算 调整现金保底每日上限。"
        )
    return (
        f"无人值守现金保底每日上限 ${cap_usd:.2f} 已用完（今日保底已用 ${used_usd:.2f}）。"
        "可在 设置 → 用量与预算 调高额度，或等次日重置。"
    )


class LocalBudgetPort:
    """Stateless local daily USD budget port backed by Postgres."""

    async def acquire(
        self,
        user_id: str,
        run_ref: str,
        spent_credits: float,
        rate_multiplier: float = 1.0,
        byok: bool = False,
        *,
        is_unattended_fallback: bool = False,
    ) -> Optional[LeaseVerdict]:
        """Acquire or renew a cash budget lease for `run_ref` (G1.1 / P0N.6).

        Even when the main turn uses an OAuth subscription (`byok=True`), subagents
        on cash models and background models (`deepseek-flash`) share the same lease
        and spend cash credits. Therefore, `byok` never bypasses the daily USD cap.
        """
        settings = get_dalton_settings().budget
        lease_ttl = int(settings.lease_ttl_seconds or 300)
        rate = Decimal(str(USD_TO_CREDITS_RATE))

        try:
            async with get_db_connection() as conn:
                async with conn.transaction():
                    summary = await reconcile_and_summarize_day(conn, user_id)
                    cfg = await resolve_user_budget_config(conn, user_id)
                    b_day, _, _, _ = _local_day_bounds(cfg["timezone"])

                    spent_usd_reported = max(
                        Decimal("0"),
                        (Decimal(str(spent_credits)) / rate).quantize(Decimal("0.000001")),
                    )

                    # Check existing reservation row for this run_ref
                    rows = summary["_raw_rows"]
                    existing = next(
                        (r for r in rows if str(r["run_ref"]) == str(run_ref)),
                        None,
                    )

                    if existing is None:
                        thread_id, workspace_id = await lookup_run_context(conn, run_ref)
                        task_cap = await resolve_effective_task_cap(
                            conn,
                            user_id,
                            thread_id,
                            workspace_id,
                            cfg["default_task_cap_usd"],
                        )
                        async with conn.cursor(row_factory=dict_row) as cur:
                            await cur.execute(
                                """
                                INSERT INTO dalton_budget_reservations (
                                    user_id, budget_day, run_ref, thread_id, workspace_id,
                                    reserved_usd, observed_usd, task_cap_usd, state,
                                    generation, expires_at, is_unattended_fallback
                                )
                                VALUES (
                                    %s, %s, %s, %s, %s,
                                    0, %s, %s, 'open',
                                    1, NOW() + (%s || ' seconds')::interval, %s
                                )
                                ON CONFLICT (run_ref) DO UPDATE
                                SET observed_usd = GREATEST(dalton_budget_reservations.observed_usd, EXCLUDED.observed_usd),
                                    is_unattended_fallback = dalton_budget_reservations.is_unattended_fallback OR EXCLUDED.is_unattended_fallback,
                                    renewed_at = NOW()
                                RETURNING *,
                                    (SELECT COALESCE(
                                         SUM(dalton_cash_usd(token_usage::jsonb, total_credits, infrastructure_credits, %s)),
                                         0
                                     )
                                     FROM conversation_usages
                                     WHERE conversation_response_id = %s) AS usage_usd
                                """,
                                (
                                    user_id,
                                    b_day,
                                    run_ref,
                                    thread_id,
                                    workspace_id,
                                    spent_usd_reported,
                                    task_cap,
                                    str(lease_ttl),
                                    bool(is_unattended_fallback),
                                    rate,
                                    run_ref,
                                ),
                            )
                            existing = dict(await cur.fetchone() or {})
                            existing["charge_usd"] = max(
                                Decimal(str(existing.get("reserved_usd") or "0")),
                                Decimal(str(existing.get("observed_usd") or "0")),
                                Decimal(str(existing.get("usage_usd") or "0")),
                            )
                    else:
                        async with conn.cursor(row_factory=dict_row) as cur:
                            await cur.execute(
                                """
                                UPDATE dalton_budget_reservations
                                SET observed_usd = GREATEST(observed_usd, %s),
                                    is_unattended_fallback = is_unattended_fallback OR %s,
                                    renewed_at = NOW()
                                WHERE run_ref = %s
                                RETURNING *
                                """,
                                (spent_usd_reported, bool(is_unattended_fallback), run_ref),
                            )
                            updated = await cur.fetchone()
                            if updated:
                                existing.update(dict(updated))
                                existing["charge_usd"] = max(
                                    Decimal(str(existing.get("reserved_usd") or "0")),
                                    Decimal(str(existing.get("observed_usd") or "0")),
                                    Decimal(str(existing.get("usage_usd") or "0")),
                                )

                    observed_usd = Decimal(str(existing.get("observed_usd") or "0"))
                    usage_for_run = Decimal(str(existing.get("usage_usd") or "0"))
                    reserved_usd = Decimal(str(existing.get("reserved_usd") or "0"))
                    task_cap_usd = (
                        Decimal(str(existing["task_cap_usd"]))
                        if existing.get("task_cap_usd") is not None
                        else None
                    )
                    generation = int(existing.get("generation") or 1)
                    eff_unattended = bool(
                        is_unattended_fallback or existing.get("is_unattended_fallback")
                    )

                    decs = summary["_decimals"]
                    daily_cap = decs["cap_usd"]
                    spent_today = decs["spent_usd"]
                    # If existing was already in summary["spent_usd"], subtract its previous charge
                    matching_summary_row = next(
                        (r for r in rows if str(r["run_ref"]) == str(run_ref)),
                        None,
                    )
                    was_in_summary = matching_summary_row is not None
                    prev_charge_in_summary = (
                        Decimal(str(matching_summary_row["charge_usd"]))
                        if matching_summary_row is not None
                        else Decimal("0")
                    )

                    this_floor = max(observed_usd, usage_for_run)
                    others = spent_today - prev_charge_in_summary
                    available = daily_cap - others - this_floor

                    unattended_cap: Decimal | None = None
                    unattended_others = Decimal("0")
                    unattended_available: Decimal | None = None
                    if eff_unattended:
                        raw_ucap = decs.get(
                            "unattended_cash_cap_usd",
                            cfg.get("unattended_cash_daily_cap_usd"),
                        )
                        unattended_cap = (
                            Decimal(str(raw_ucap))
                            if raw_ucap is not None
                            else Decimal("0")
                        )
                        unattended_spent_today = Decimal(
                            str(decs.get("unattended_fallback_spent_usd") or "0")
                        )
                        was_unattended_in_summary = bool(
                            matching_summary_row is not None
                            and matching_summary_row.get("is_unattended_fallback")
                        )
                        prev_unattended = (
                            prev_charge_in_summary
                            if was_unattended_in_summary
                            else Decimal("0")
                        )
                        unattended_others = unattended_spent_today - prev_unattended
                        unattended_available = (
                            unattended_cap - unattended_others - this_floor
                        )
                        effective_available = min(available, unattended_available)
                    else:
                        effective_available = available

                    chunk_usd = Decimal(str(settings.reserve_chunk_usd or 1.00))
                    if task_cap_usd is not None:
                        task_left = task_cap_usd - this_floor
                        grant = min(chunk_usd, effective_available, task_left)
                    else:
                        task_left = None
                        grant = min(chunk_usd, effective_available)

                    if grant > Decimal("0"):
                        new_reserved = max(reserved_usd, this_floor + grant)
                        async with conn.cursor(row_factory=dict_row) as cur:
                            await cur.execute(
                                """
                                UPDATE dalton_budget_reservations
                                SET reserved_usd = %s,
                                    state = CASE WHEN state = 'released' THEN 'open' ELSE state END,
                                    is_unattended_fallback = is_unattended_fallback OR %s,
                                    renewed_at = NOW(),
                                    expires_at = NOW() + (%s || ' seconds')::interval,
                                    generation = generation + 1
                                WHERE run_ref = %s
                                RETURNING generation
                                """,
                                (new_reserved, eff_unattended, str(lease_ttl), run_ref),
                            )
                            g_row = await cur.fetchone()
                            if g_row:
                                generation = int(g_row["generation"])

                        return LeaseVerdict(
                            granted=True,
                            ceiling_credits=float(new_reserved * rate),
                            ttl_seconds=float(lease_ttl),
                            generation=generation,
                        )

                    # Denied on fresh zero-charge row: avoid leaving an orphan open $0 row.
                    if (
                        not was_in_summary
                        and this_floor == Decimal("0")
                        and reserved_usd == Decimal("0")
                    ):
                        async with conn.cursor() as cur:
                            await cur.execute(
                                """
                                DELETE FROM dalton_budget_reservations
                                WHERE run_ref = %s
                                  AND reserved_usd = 0
                                  AND observed_usd = 0
                                """,
                                (run_ref,),
                            )

                    # Denied: determine whether task cap, unattended cash cap, or daily cap triggered
                    spent_reported_out = float(others + this_floor)
                    if (
                        task_left is not None
                        and task_left <= Decimal("0")
                        and effective_available > Decimal("0")
                    ):
                        q_type = "dalton_task_cap"
                        msg = format_task_cap_exhausted_message(
                            task_cap_usd or Decimal("0"), this_floor
                        )
                        cap_val = float(task_cap_usd or Decimal("0"))
                    elif (
                        eff_unattended
                        and unattended_available is not None
                        and unattended_available <= Decimal("0")
                        and available > Decimal("0")
                    ):
                        q_type = "dalton_daily_budget"
                        msg = format_unattended_cash_cap_exhausted_message(
                            unattended_cap or Decimal("0"),
                            unattended_others + this_floor,
                        )
                        cap_val = float(unattended_cap or Decimal("0"))
                        spent_reported_out = float(unattended_others + this_floor)
                    else:
                        q_type = "dalton_daily_budget"
                        settled_total = decs["settled_usd"] + decs["unreserved_usage_usd"]
                        open_total = decs["open_reserved_usd"] + decs["expired_conservative_usd"]
                        msg = format_daily_budget_exhausted_message(
                            daily_cap,
                            settled_total,
                            open_total,
                            configured=bool(summary.get("configured", True)),
                        )
                        cap_val = float(daily_cap)

                    return LeaseVerdict(
                        granted=False,
                        ceiling_credits=float(this_floor * rate),
                        ttl_seconds=float(lease_ttl),
                        generation=generation,
                        quota={
                            "type": q_type,
                            "message": msg,
                            "spent_usd": spent_reported_out,
                            "cap_usd": cap_val,
                            "open_reservations_usd": float(decs["open_reserved_usd"]),
                        },
                    )
        except Exception as exc:
            logger.error("[DaltonBudget] acquire failed for run_ref=%s: %s", run_ref, exc, exc_info=True)
            return None

    async def release(
        self,
        user_id: str,
        run_ref: str,
        generation: Optional[int] = None,
    ) -> None:
        try:
            async with get_db_connection() as conn:
                async with conn.transaction():
                    await release_reservation(conn, run_ref, generation=generation)
                    # Trigger a lazy reconcile right away if usage was already settled
                    await reconcile_and_summarize_day(conn, user_id)
        except Exception as exc:
            logger.warning("[DaltonBudget] release failed for run_ref=%s: %s", run_ref, exc)

    async def capability(self) -> Optional[dict]:
        settings = get_dalton_settings().budget
        return {
            "enabled": True,
            "lease_ttl_seconds": int(settings.lease_ttl_seconds or 300),
            "mode": "dalton-local",
        }

    async def heartbeat(
        self,
        kind: credit_ledger.RunKind,
        run_ref: str,
        credits: float,
    ) -> Optional[bool]:
        return await credit_ledger.heartbeat(kind, run_ref, credits)


LOCAL_PORT = LocalBudgetPort()
