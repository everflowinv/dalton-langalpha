"""LocalBudgetPort compatible with `PlatformCreditGatePort` and `FakePort` (P0.8 §5, P0N.6, G1)."""

from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal
from typing import Any, Optional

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
from harness.agent.middleware.credit_gate import LeaseVerdict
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
        "可在 设置 → 用量与预算 调高额度，或等每日 00:00（部署时区）重置。"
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
            "自动任务的每日现金上限当前为 $0.00（只用订阅额度）。"
            "如需在订阅额度用完后继续按量付费，可在 设置 → 用量与预算 调整「订阅额度用完后，自动任务每天最多花多少现金」。"
        )
    return (
        f"自动任务的每日现金上限 ${cap_usd:.2f} 已用完（今日已用 ${used_usd:.2f}）。"
        "可在 设置 → 用量与预算 调高「订阅额度用完后，自动任务每天最多花多少现金」，或等次日重置。"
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
        conn: Any = None,
    ) -> Optional[LeaseVerdict]:
        """Acquire or renew a cash budget lease for `run_ref` (G1.1 / P0N.6).

        Even when the main turn uses an OAuth subscription (`byok=True`), subagents
        on cash models and pay-as-you-go background models share the same lease
        and spend cash credits. Therefore, `byok` never bypasses the daily USD cap.

        When ``conn`` is supplied, executes inside the caller's open transaction
        (e.g., ``START``) so reservation and run persistence commit or roll back
        atomically. Cash-fallback reservations and conversions to cash fallback
        lock, summarize, and write on the existing reservation's original
        ``budget_day``; ordinary leases keep the main-branch current-day behavior.
        """
        settings = get_dalton_settings().budget
        lease_ttl = int(settings.lease_ttl_seconds or 300)
        rate = Decimal(str(USD_TO_CREDITS_RATE))

        async def _probe_unattended_budget_day(db_conn: Any) -> date | None:
            async with db_conn.cursor(row_factory=dict_row) as cur:
                if is_unattended_fallback:
                    await cur.execute(
                        """
                        SELECT budget_day
                        FROM dalton_budget_reservations
                        WHERE run_ref = %s
                        """,
                        (run_ref,),
                    )
                else:
                    await cur.execute(
                        """
                        SELECT budget_day
                        FROM dalton_budget_reservations
                        WHERE run_ref = %s AND is_unattended_fallback = TRUE
                        """,
                        (run_ref,),
                    )
                row = await cur.fetchone()
            if isinstance(row, dict) and isinstance(row.get("budget_day"), date):
                return row["budget_day"]
            return None

        async def _run_in_tx(
            db_conn: Any,
            forced_budget_day: date | None = None,
            *,
            allow_cross_day_retry: bool = True,
        ) -> tuple[Optional[LeaseVerdict], date | None]:
            target_day = (
                forced_budget_day
                if forced_budget_day is not None
                else await _probe_unattended_budget_day(db_conn)
            )
            if target_day is not None:
                summary = await reconcile_and_summarize_day(
                    db_conn, user_id, budget_day=target_day
                )
            else:
                summary = await reconcile_and_summarize_day(db_conn, user_id)
            cfg = await resolve_user_budget_config(db_conn, user_id)
            b_day, _, _, _ = _local_day_bounds(cfg["timezone"], budget_day=target_day)

            spent_usd_reported = max(
                Decimal("0"),
                (Decimal(str(spent_credits)) / rate).quantize(Decimal("0.000001")),
            )

            # Immutable snapshot of pre-update summary state (never mutate summary["_raw_rows"]).
            rows = summary["_raw_rows"]
            matching_summary_row = next(
                (r for r in rows if str(r["run_ref"]) == str(run_ref)),
                None,
            )

            existing_off_day_row: dict[str, Any] | None = None
            if matching_summary_row is None and target_day is None:
                async with db_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT budget_day, is_unattended_fallback,
                               reserved_usd, observed_usd, task_cap_usd, generation
                        FROM dalton_budget_reservations
                        WHERE run_ref = %s
                        """,
                        (run_ref,),
                    )
                    probed = await cur.fetchone()
                if isinstance(probed, dict):
                    probed_day = probed.get("budget_day")
                    probed_unattended = bool(probed.get("is_unattended_fallback"))
                    # Midnight insert-race guard for cash fallback reservations and conversions:
                    # retry cleanly on the row's original budget_day so at most one day lock is held per tx.
                    if (
                        isinstance(probed_day, date)
                        and probed_day != b_day
                        and (is_unattended_fallback or probed_unattended)
                    ):
                        if allow_cross_day_retry:
                            return None, probed_day
                        summary = await reconcile_and_summarize_day(
                            db_conn, user_id, budget_day=probed_day
                        )
                        b_day = probed_day
                        rows = summary["_raw_rows"]
                        matching_summary_row = next(
                            (r for r in rows if str(r["run_ref"]) == str(run_ref)),
                            None,
                        )
                    elif not is_unattended_fallback and not probed_unattended:
                        # Ordinary cross-midnight renewal: keep today's summary (main-branch behavior),
                        # while preserving the existing row's reserved/observed/task_cap/generation state.
                        existing_off_day_row = dict(probed)

            was_in_summary = matching_summary_row is not None
            prev_charge_in_summary = (
                Decimal(str(matching_summary_row["charge_usd"]))
                if matching_summary_row is not None
                else Decimal("0")
            )
            was_unattended_in_summary = bool(
                matching_summary_row is not None
                and matching_summary_row.get("is_unattended_fallback")
            )
            existing_state_row = matching_summary_row or existing_off_day_row
            prev_reserved_usd = (
                Decimal(str(existing_state_row.get("reserved_usd") or "0"))
                if existing_state_row is not None
                else Decimal("0")
            )
            prev_observed_usd = (
                Decimal(str(existing_state_row.get("observed_usd") or "0"))
                if existing_state_row is not None
                else Decimal("0")
            )

            thread_id: str | None = None
            workspace_id: str | None = None
            if matching_summary_row is None:
                if existing_off_day_row is not None:
                    task_cap_usd = (
                        Decimal(str(existing_off_day_row["task_cap_usd"]))
                        if existing_off_day_row.get("task_cap_usd") is not None
                        else None
                    )
                    generation = int(existing_off_day_row.get("generation") or 1)
                else:
                    thread_id, workspace_id = await lookup_run_context(db_conn, run_ref)
                    task_cap_usd = await resolve_effective_task_cap(
                        db_conn,
                        user_id,
                        thread_id,
                        workspace_id,
                        cfg["default_task_cap_usd"],
                    )
                    generation = 1
                async with db_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT COALESCE(
                            SUM(dalton_cash_usd(token_usage::jsonb, total_credits, infrastructure_credits, %s)),
                            0
                        ) AS usage_usd
                        FROM conversation_usages
                        WHERE conversation_response_id = %s
                        """,
                        (rate, run_ref),
                    )
                    u_row = await cur.fetchone()
                usage_for_run = Decimal(str((u_row or {}).get("usage_usd") or "0"))
            else:
                usage_for_run = Decimal(str(matching_summary_row.get("usage_usd") or "0"))
                task_cap_usd = (
                    Decimal(str(matching_summary_row["task_cap_usd"]))
                    if matching_summary_row.get("task_cap_usd") is not None
                    else None
                )
                generation = int(matching_summary_row.get("generation") or 1)

            observed_usd = max(prev_observed_usd, spent_usd_reported)
            reserved_usd = prev_reserved_usd
            eff_unattended = bool(is_unattended_fallback or was_unattended_in_summary)

            decs = summary["_decimals"]
            daily_cap = decs["cap_usd"]
            spent_today = decs["spent_usd"]

            this_floor = max(observed_usd, usage_for_run)
            others = spent_today - prev_charge_in_summary
            daily_cap_for_this_run = daily_cap - others
            available = daily_cap_for_this_run - this_floor

            unattended_cap: Decimal | None = None
            unattended_others = Decimal("0")
            unattended_max_for_this_run: Decimal | None = None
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
                prev_unattended = (
                    prev_charge_in_summary
                    if was_unattended_in_summary
                    else Decimal("0")
                )
                unattended_others = unattended_spent_today - prev_unattended
                unattended_max_for_this_run = unattended_cap - unattended_others
                unattended_available = unattended_max_for_this_run - this_floor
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

            candidate_reserved = max(reserved_usd, this_floor + grant)
            # When converting a shared normal reservation into unattended cash fallback
            # (or renewing an unattended fallback row), the ENTIRE resulting reservation
            # must fit inside the unattended cash daily cap and total daily cap.
            unattended_whole_fits = (not eff_unattended) or (
                unattended_max_for_this_run is not None
                and candidate_reserved <= unattended_max_for_this_run
            )
            daily_whole_fits = (not eff_unattended) or (
                candidate_reserved <= daily_cap_for_this_run
            )

            if grant > Decimal("0") and unattended_whole_fits and daily_whole_fits:
                new_reserved = candidate_reserved
                async with db_conn.cursor(row_factory=dict_row) as cur:
                    if not was_in_summary:
                        await cur.execute(
                            """
                            INSERT INTO dalton_budget_reservations (
                                user_id, budget_day, run_ref, thread_id, workspace_id,
                                reserved_usd, observed_usd, task_cap_usd, state,
                                generation, expires_at, is_unattended_fallback
                            )
                            VALUES (
                                %s, %s, %s, %s, %s,
                                %s, %s, %s, 'open',
                                1, NOW() + (%s || ' seconds')::interval, %s
                            )
                            ON CONFLICT (run_ref) DO UPDATE
                            SET reserved_usd = GREATEST(dalton_budget_reservations.reserved_usd, EXCLUDED.reserved_usd),
                                observed_usd = GREATEST(dalton_budget_reservations.observed_usd, EXCLUDED.observed_usd),
                                state = CASE
                                    WHEN dalton_budget_reservations.state = 'released' THEN 'open'
                                    ELSE dalton_budget_reservations.state
                                END,
                                is_unattended_fallback = dalton_budget_reservations.is_unattended_fallback OR EXCLUDED.is_unattended_fallback,
                                renewed_at = NOW(),
                                expires_at = EXCLUDED.expires_at,
                                generation = dalton_budget_reservations.generation + 1
                            RETURNING generation
                            """,
                            (
                                user_id,
                                b_day,
                                run_ref,
                                thread_id,
                                workspace_id,
                                new_reserved,
                                observed_usd,
                                task_cap_usd,
                                str(lease_ttl),
                                eff_unattended,
                            ),
                        )
                    else:
                        await cur.execute(
                            """
                            UPDATE dalton_budget_reservations
                            SET reserved_usd = %s,
                                observed_usd = GREATEST(observed_usd, %s),
                                state = CASE WHEN state = 'released' THEN 'open' ELSE state END,
                                is_unattended_fallback = is_unattended_fallback OR %s,
                                renewed_at = NOW(),
                                expires_at = NOW() + (%s || ' seconds')::interval,
                                generation = generation + 1
                            WHERE run_ref = %s
                            RETURNING generation
                            """,
                            (
                                new_reserved,
                                observed_usd,
                                eff_unattended,
                                str(lease_ttl),
                                run_ref,
                            ),
                        )
                    g_row = await cur.fetchone()
                    if g_row and g_row.get("generation") is not None:
                        generation = int(g_row["generation"])

                return (
                    LeaseVerdict(
                        granted=True,
                        ceiling_credits=float(new_reserved * rate),
                        ttl_seconds=float(lease_ttl),
                        generation=generation,
                    ),
                    None,
                )

            # Denied: never stamp is_unattended_fallback=TRUE and never leave a phantom $0 row.
            if (was_in_summary or existing_off_day_row is not None) and spent_usd_reported > prev_observed_usd:
                async with db_conn.cursor() as cur:
                    await cur.execute(
                        """
                        UPDATE dalton_budget_reservations
                        SET observed_usd = GREATEST(observed_usd, %s),
                            renewed_at = NOW()
                        WHERE run_ref = %s
                        """,
                        (spent_usd_reported, run_ref),
                    )

            spent_reported_out = float(others + this_floor)
            if (
                task_left is not None
                and task_left <= Decimal("0")
                and effective_available > Decimal("0")
                and unattended_whole_fits
            ):
                q_type = "dalton_task_cap"
                msg = format_task_cap_exhausted_message(
                    task_cap_usd or Decimal("0"), this_floor
                )
                cap_val = float(task_cap_usd or Decimal("0"))
            elif (
                eff_unattended
                and (
                    not unattended_whole_fits
                    or (
                        unattended_available is not None
                        and unattended_available <= Decimal("0")
                    )
                )
                and available > Decimal("0")
                and daily_whole_fits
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

            quota_payload: dict[str, Any] = {
                "type": q_type,
                "message": msg,
                "spent_usd": spent_reported_out,
                "cap_usd": cap_val,
                "open_reservations_usd": float(decs["open_reserved_usd"]),
            }
            if eff_unattended:
                quota_payload["is_unattended_fallback"] = True
            elif not was_in_summary:
                # Same bookkeeping as before cash fallback existed: a first ordinary
                # lease that is refused still leaves a zero-reserved row, so the run
                # shows in the day's budget detail.
                async with db_conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO dalton_budget_reservations (
                            user_id, budget_day, run_ref, thread_id, workspace_id,
                            reserved_usd, observed_usd, task_cap_usd, state,
                            generation, expires_at
                        )
                        VALUES (%s, %s, %s, %s, %s, 0, %s, %s, 'open', 1,
                                NOW() + (%s || ' seconds')::interval)
                        ON CONFLICT (run_ref) DO NOTHING
                        """,
                        (
                            user_id,
                            b_day,
                            run_ref,
                            thread_id,
                            workspace_id,
                            observed_usd,
                            task_cap_usd,
                            str(lease_ttl),
                        ),
                    )

            return (
                LeaseVerdict(
                    granted=False,
                    ceiling_credits=float(this_floor * rate),
                    ttl_seconds=float(lease_ttl),
                    generation=generation,
                    quota=quota_payload,
                ),
                None,
            )

        try:
            if conn is not None:
                verdict, _ = await _run_in_tx(conn, allow_cross_day_retry=False)
                return verdict

            forced_day: date | None = None
            for attempt in range(2):
                async with get_db_connection() as db_conn:
                    async with db_conn.transaction():
                        verdict, retry_day = await _run_in_tx(
                            db_conn,
                            forced_budget_day=forced_day,
                            allow_cross_day_retry=(attempt == 0),
                        )
                        if retry_day is None:
                            return verdict
                        forced_day = retry_day
            return None
        except Exception as exc:
            logger.error("[DaltonBudget] acquire failed for run_ref=%s: %s", run_ref, exc, exc_info=True)
            return None

    async def release(
        self,
        user_id: str,
        run_ref: str,
        generation: Optional[int] = None,
        *,
        clear_unattended_fallback: bool = False,
    ) -> None:
        try:
            async with get_db_connection() as conn:
                async with conn.transaction():
                    if clear_unattended_fallback:
                        await release_reservation(
                            conn,
                            run_ref,
                            generation=generation,
                            clear_unattended_fallback=True,
                        )
                    else:
                        await release_reservation(conn, run_ref, generation=generation)
                    # Trigger a lazy reconcile right away if usage was already settled
                    await reconcile_and_summarize_day(conn, user_id)
        except Exception as exc:
            logger.warning("[DaltonBudget] release failed for run_ref=%s: %s", run_ref, exc)

    async def account_refusal(self, user_id: str) -> Optional[BaseException]:
        """Dalton has no account suspension: an account always may work.

        The upstream gate asks this at every model boundary (sync17); without it
        each boundary logged a caught AttributeError."""
        return None

    def tool_credits(self, usage: dict[str, int]) -> float:
        """Tool usage is not charged against the Dalton budget (unchanged from
        before sync17); the budget counts model spend only."""
        return 0.0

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
