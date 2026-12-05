# ruff: noqa: BLE001
"""Research Director & automation scheduling tools for Dalton (PK.15, PK.19)."""

from __future__ import annotations

import json
import logging
import re
from datetime import date
from typing import Any, Mapping

from fastapi import HTTPException
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool

from src.dalton.auth import (
    resolve_caller_home_workspace_id,
    verify_workspace_access,
)
from src.dalton.autonomy.board import (
    build_coverage_board,
    resolve_decision_impact,
)
from src.dalton.autonomy.schedule import (
    schedule_dalton_automation_helper,
)
from src.dalton.autonomy.tracking import (
    _resolve_workspace_ticker,
    disable_tracking,
    enable_tracking,
    get_tracking_status,
    resolve_workspace_id_by_ticker,
    resolve_workspace_id_by_ticker_any_owner,
    system_job_viewer_context,
)
from src.dalton.capabilities import (
    CapabilityId,
    has_capability,
    is_ops_jobs_enabled,
)
from src.dalton.coverage.models import (
    canonical_ledger_sha256,
    validate_earnings_calendar_ledger,
)
from src.dalton.coverage.service import publish_user_earnings_calendar_mirror
from src.dalton.coverage.unit_errors import coverage_unit_error_detail
from src.dalton.coverage.units import (
    archive_coverage_unit,
    bind_coverage_unit_workspace,
    get_registered_units,
    register_coverage_unit,
    unbind_coverage_unit_workspace,
)
from src.dalton.database import plans as plans_db
from src.dalton.database import watch as watch_db
from src.dalton.settings import is_coverage_units_enabled

logger = logging.getLogger(__name__)

_QUARTER_PREFIX_RE = re.compile(
    r"^\s*(FY\d{2,4}[\s-]*(?:Q[1-4]|H[12]|FY)|[1-4]Q\d{2,4}|[12]H\d{2,4}|\d{4}[\s-]*(?:Q[1-4]|H[12])|F?Q[1-4][\s-]*\d{2,4}|FY\d{2,4})(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def _extract_quarter_prefix(note: str | None) -> str | None:
    """Extract normalized leading fiscal quarter token (e.g. ``FY26Q3``) from ``note``."""
    raw = str(note or "").strip()
    if not raw:
        return None
    m = _QUARTER_PREFIX_RE.match(raw)
    if not m:
        return None
    return re.sub(r"[\s-]+", "", m.group(1)).upper()


def _contains_date_token(text: str, token: str) -> bool:
    """Return True iff ``token`` appears in ``text`` as a complete date token (so ``10/1`` does not match ``10/15``)."""
    if not text or not token:
        return False
    pattern = rf"(?<![0-9/\-]){re.escape(token)}(?![0-9/\-])"
    return bool(re.search(pattern, text))


def _format_rescheduled_note(base_note: str | None, old_date: str, new_date: str) -> str:
    """Preserve ``old_date`` in ``note`` when an event is rescheduled (e.g. ``原 10/27，改期``)."""
    clean_old = str(old_date or "").strip()
    clean_new = str(new_date or "").strip()
    note_str = str(base_note or "").strip()
    if not clean_old or not clean_new or clean_old == clean_new:
        return note_str

    mm_dd = clean_old
    mm_dd_padded = clean_old
    parts = clean_old.split("-")
    if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
        mm_dd = f"{int(parts[1])}/{int(parts[2])}"
        mm_dd_padded = f"{int(parts[1]):02d}/{int(parts[2]):02d}"

    if any(_contains_date_token(note_str, tok) for tok in (clean_old, mm_dd, mm_dd_padded)):
        if "改期" not in note_str:
            return f"{note_str}（改期）"
        return note_str

    tag = f"原 {mm_dd}，改期" if mm_dd == clean_old else f"原 {mm_dd}，改期（{clean_old}）"
    return f"{note_str}（{tag}）" if note_str else tag


_UNSET_DATE = "__UNSET__"


def _render_daily_plan_markdown(
    *,
    plan_date: str,
    budget: dict[str, Any],
    dispatches: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    pm_attention: list[dict[str, Any]],
) -> str:
    cap = float(budget.get("cap_usd") or budget.get("daily_cap_usd") or 0.0)
    spent = float(budget.get("spent_usd") or budget.get("spent_today_usd") or 0.0)
    rem = float(budget.get("remaining_usd") or 0.0)
    res = float(budget.get("reserve_for_events_usd") or 0.0)
    planned = sum(float(d.get("est_usd") or 0.0) for d in dispatches if isinstance(d, dict))

    lines = [
        f"# Dalton 研究总监每日调度计划（{plan_date}）",
        "",
        "## 1. 今日预算与额度快照",
        "",
        f"- 日预算上限：`${cap:.2f}`",
        f"- 今日已花费：`${spent:.2f}`",
        f"- 今日剩余额度：`${rem:.2f}`（事件预留 `${res:.2f}`，可派单额度 `${max(0.0, rem - res):.2f}`）",
        f"- 本次计划预计花费：`${planned:.2f}`",
        "",
        "## 2. 今日派单（Dispatches）",
        "",
    ]
    if not dispatches:
        lines.append("- 今日无派单任务。")
    else:
        lines.extend(
            [
                "| # | 公司 | 任务类型 | 任务说明 | 这个问题解决后会改变哪个决定 | 预计花费 (USD) | 依据 |",
                "|---:|---|---|---|---|---:|---|",
            ]
        )
        for idx, d in enumerate(dispatches, start=1):
            t = d.get("ticker") or "-"
            k = d.get("kind") or "research"
            task_str = d.get("task") or d.get("instruction") or ""
            est = float(d.get("est_usd") or 0.0)
            why = d.get("why") or ""
            decision_impact = resolve_decision_impact(d) or "-"
            lines.append(
                f"| {idx} | **{t}** | `{k}` | {task_str} | {decision_impact} | ${est:.2f} | {why} |"
            )

    lines.extend(["", "## 3. 暂缓 / 未入选事项（Skipped）", ""])
    if not skipped:
        lines.append("- 无暂缓事项。")
    else:
        for s in skipped:
            lines.append(
                f"- **{s.get('ticker') or '-'}**：{s.get('task') or ''} — 原因：{s.get('reason') or '超出额度/退避中'}"
            )

    lines.extend(["", "## 4. 等待 PM 裁决事项（PM Attention）", ""])
    if not pm_attention:
        lines.append("- 当前无等待 PM 裁决事项。")
    else:
        for p in pm_attention:
            lines.append(f"- **{p.get('ticker') or '-'}**：{p.get('what') or p.get('title') or ''}")

    return "\n".join(lines) + "\n"


class _InputRefused(ValueError):
    """A cross-unit request's association failed validation (codex r1 #11).

    Distinct from a plain ValueError so the tool layer can return the specific
    error code instead of a generic invalid_input.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


TRACKING_OWNER_ONLY_DETAIL = (
    "自动跟踪（及调度类自动化任务）只能由工作区所有者开启或停用；"
    "当前用户不是该工作区的所有者。")


async def _verify_tracking_workspace_owner(workspace_id: str, user_id: str) -> str:
    """Verify caller may mutate tracking/system jobs on ``workspace_id`` and return effective task owner."""
    from src.dalton.access_tiers import is_admin_user
    from src.dalton.autonomy.tracking import resolve_workspace_tracking_owner
    from src.dalton.database.coverage_units import get_active_unit_by_workspace
    from src.dalton.settings import (
        is_coverage_units_enabled,
        is_dalton_auth_enabled,
    )
    from src.dalton.sharing import ColleagueAccessRevokedError, require_workspace_access

    uid = str(user_id or "").strip()
    is_pm = await is_admin_user(uid, include_config_defaults=True)
    units_on = is_coverage_units_enabled()

    if units_on and is_dalton_auth_enabled():
        ws_row: dict[str, Any] | None = None
        if units_on:
            try:
                ws_row = await require_workspace_access(
                    workspace_id, uid, channel="web", need="read"
                )
            except ColleagueAccessRevokedError as exc:
                raise HTTPException(
                    status_code=403, detail=TRACKING_OWNER_ONLY_DETAIL
                ) from exc
            except HTTPException as exc:
                if exc.status_code == 403:
                    raise HTTPException(
                        status_code=403, detail=TRACKING_OWNER_ONLY_DETAIL
                    ) from exc
                raise
            unit = await get_active_unit_by_workspace(workspace_id)
            if unit is not None:
                from src.dalton.access_tiers import classify_owner_tier

                ws_owner = str((ws_row or {}).get("user_id") or "").strip()
                if ws_owner and ws_owner != uid:
                    owner_tier = await classify_owner_tier(ws_owner)
                    if owner_tier == "unknown":
                        raise HTTPException(status_code=404, detail="Workspace not found")
                    if owner_tier == "external":
                        raise HTTPException(
                            status_code=403, detail=TRACKING_OWNER_ONLY_DETAIL
                        )
                lead_uid = str(
                    unit.get("lead_analyst_user_id")
                    or unit.get("owner_user_id")
                    or ""
                ).strip() or ws_owner
                if is_pm:
                    return lead_uid
                if uid != lead_uid:
                    raise HTTPException(
                        status_code=403, detail=TRACKING_OWNER_ONLY_DETAIL
                    )
                try:
                    await require_workspace_access(
                        workspace_id, uid, channel="web", need="write", workspace=ws_row
                    )
                except ColleagueAccessRevokedError as exc:
                    raise HTTPException(
                        status_code=403, detail=TRACKING_OWNER_ONLY_DETAIL
                    ) from exc
                except HTTPException as exc:
                    if exc.status_code == 403:
                        raise HTTPException(
                            status_code=403, detail=TRACKING_OWNER_ONLY_DETAIL
                        ) from exc
                    raise
                return lead_uid

    try:
        ws_row = await verify_workspace_access(workspace_id, uid)
    except HTTPException as exc:
        if exc.status_code == 403:
            raise HTTPException(
                status_code=403, detail=TRACKING_OWNER_ONLY_DETAIL
            ) from exc
        raise
    task_owner = await resolve_workspace_tracking_owner(workspace_id, ws_row)
    ws_owner = str((ws_row or {}).get("user_id") or uid).strip()
    if units_on and is_dalton_auth_enabled() and task_owner and uid != task_owner and not is_pm:
        raise HTTPException(status_code=403, detail=TRACKING_OWNER_ONLY_DETAIL)
    return task_owner or ws_owner


async def _resolve_system_job_owner_ws(
    scope: str, target: str, user_id: str
) -> tuple[str, str] | None:
    """``(workspace_id, owner_id)`` for a company/sector system-job key's
    workspace when the caller can READ it (round-4 decision 3).

    Every candidate passes a real ``verify_workspace_access(need='read',
    channel='cos')`` — an unreadable workspace is skipped silently, never
    raised, so to an unauthorized caller it is indistinguishable from a
    nonexistent one. ``None`` means "no readable match" and the caller answers
    the same "not found" it would for a missing key."""
    from src.server.database import workspace as ws_db

    async def _readable_owner_ws(
        ws_id: str,
        *,
        unit: Mapping[str, Any] | None = None,
    ) -> tuple[str, str] | None:
        from src.dalton.settings import is_coverage_units_enabled
        from src.dalton.sharing import require_workspace_access

        try:
            ws = await ws_db.get_workspace(ws_id)
            if not ws:
                return None
            resolved_id = str(ws.get("workspace_id") or "").strip()
            owner = str(ws.get("user_id") or "").strip()
            if not resolved_id or not owner:
                return None
            await verify_workspace_access(
                resolved_id, user_id, need="read", channel="cos"
            )
            if is_coverage_units_enabled():
                await require_workspace_access(
                    resolved_id, user_id, channel="web", need="read"
                )
            from src.dalton.autonomy.tracking import resolve_workspace_tracking_owner

            task_owner = (
                await resolve_workspace_tracking_owner(resolved_id, ws, unit=unit)
                or owner
            )
            return resolved_id, task_owner
        except HTTPException:
            return None

    if scope == "company":
        if len(target) >= 32 and "-" in target:
            return await _readable_owner_ws(target)
        # The caller's own workspace first, then cross-owner readable ones.
        owned_ws = await resolve_workspace_id_by_ticker(target, user_id)
        if owned_ws:
            return await _readable_owner_ws(str(owned_ws))
        any_ws = await resolve_workspace_id_by_ticker_any_owner(target, user_id)
        if any_ws:
            return await _readable_owner_ws(any_ws)
        return None
    if scope == "sector":
        from src.dalton.access_tiers import is_internal_or_admin
        from src.dalton.coverage.identity import CoverageIdentityUnavailableError
        from src.dalton.settings import is_coverage_units_enabled

        if not is_coverage_units_enabled():
            return None
        if not await is_internal_or_admin(user_id):
            return None
        lowered = str(target or "").strip().lower()
        try:
            units = await get_registered_units()
        except CoverageIdentityUnavailableError:
            raise
        except Exception as exc:
            logger.warning(
                "[DALTON_DIRECTOR_TOOLS] sector registry unavailable resolving %s: %s",
                target,
                exc,
            )
            raise CoverageIdentityUnavailableError(
                "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。"
            ) from exc
        for unit in units:
            if str(unit.get("kind") or "") != "sector":
                continue
            slug = str(unit.get("slug") or "").strip().lower()
            unit_id = str(unit.get("unit_id") or "").strip().lower()
            if lowered not in (slug, unit_id):
                continue
            bound_ws = str(unit.get("workspace_id") or "").strip()
            # Round-5 item 3: keep looking past unreadable same-name
            # candidates — only a READABLE match resolves.
            resolved = (
                await _readable_owner_ws(bound_ws, unit=unit)
                if bound_ws
                else None
            )
            if resolved is not None:
                return resolved
        return None
    return None


def _build_system_jobs_description(
    *,
    data_jobs_enabled: bool,
    ops_jobs_enabled: bool,
    channel_gateway_enabled: bool = True,
    role: str = "chief_of_staff",
) -> str:
    """Build role- and capability-gated docstring for ``dalton_system_jobs``."""
    if role != "chief_of_staff":
        return (
            "Inspect, toggle, or immediately trigger tracking jobs for the current workspace.\n\n"
            'When `action="run_now"` succeeds, always inform the user that the job runs asynchronously '
            "in the background and state where to check the result (`where_to_check`).\n\n"
            "Args:\n"
            '    action: `"list"` / `"status"`, `"enable"`, `"disable"`, or `"run_now"`.\n'
            '    key: Optional workspace job key (e.g. `"company:NVDA"`); defaults to the current workspace.\n\n'
            "Returns:\n"
            "    JSON object with job status (`on` | `off` | `partial` | `unknown`) or async `run_now` dispatch details (`async`, `where_to_check`, `message`)."
        )

    scope_parts = ["company", "Home"]
    if data_jobs_enabled:
        scope_parts.append("data")
    if ops_jobs_enabled:
        scope_parts.append("ops")
    if len(scope_parts) == 2:
        scopes_str = f"{scope_parts[0]} and {scope_parts[1]} scopes"
    else:
        scopes_str = ", ".join(scope_parts[:-1]) + f", and {scope_parts[-1]} scopes"

    verbs = (
        "Inspect, toggle, update, rollback, or immediately trigger"
        if data_jobs_enabled
        else "Inspect, toggle, or immediately trigger"
    )
    home_tasks_str = (
        "`dalton-earnings-calendar`, `dalton-director-daily`, "
        "`dalton-director-weekly`, `dalton-data-health`"
    )

    data_use_line = (
        "\nmanage company-wide data tasks (`data:<job_key>`),"
        if data_jobs_enabled
        else ""
    )
    notify_clause = " and `notify_routes`" if channel_gateway_enabled else ""
    data_detail_block = (
        "\nFor `data:<job_key>` (Chief of Staff + internal/admin only),\n"
        f"`update`/`enable`/`disable` also support modifying schedule (`cron_expr`, `timezone`){notify_clause}, and `rollback` restores the previous version."
        if data_jobs_enabled
        else ""
    )
    ops_prefix = "Ops jobs (`ops-*`) are strictly read-only. " if ops_jobs_enabled else ""
    action_desc = (
        '`"list"` (all jobs), `"status"` (single job by `key`), `"enable"`, `"disable"`, `"update"`, `"rollback"`, `"run_now"`, `"get_cash_fallback_cap"`, or `"set_cash_fallback_cap"`.'
        if data_jobs_enabled
        else '`"list"` (all jobs), `"status"` (single job by `key`), `"enable"`, `"disable"`, `"run_now"`, `"get_cash_fallback_cap"`, or `"set_cash_fallback_cap"`.'
    )
    key_examples = ['`"dalton-data-health"`', '`"company:NVDA"`']
    if data_jobs_enabled:
        key_examples.append('`"data:softbank-nav-monitor"`')
    if ops_jobs_enabled:
        key_examples.append('`"ops-db-backup"`')
    key_examples_str = ", ".join(key_examples)
    data_args_lines: list[str] = []
    if data_jobs_enabled:
        data_args_lines.extend(
            [
                "\n    cron_expr: Optional 5-field cron expression when updating a `data:<job_key>` task.",
                '\n    timezone: Optional IANA timezone name (e.g. `"America/New_York"`, `"UTC"`) when updating a `data:<job_key>` task.',
            ]
        )
        if channel_gateway_enabled:
            data_args_lines.append(
                "\n    notify_routes: Optional list of notification target strings when updating a `data:<job_key>` task."
            )
    data_args_block = "".join(data_args_lines)
    version_clause = " config version details," if data_jobs_enabled else ""

    return (
        f"{verbs} Dalton system jobs across {scopes_str}.\n\n"
        "Use when the user asks to view all scheduled jobs, enable/disable global Home tasks\n"
        f"({home_tasks_str}),\n"
        f"manage company auto-tracking (`company:<TICKER>`),{data_use_line}\n"
        'or read/update the unattended cash fallback daily cap (`action="get_cash_fallback_cap"` / `action="set_cash_fallback_cap"`,\n'
        f'`scope="personal" | "company"`, `cap_usd >= 0`, Chief of Staff only; company scope requires admin).{data_detail_block}\n'
        f'{ops_prefix}When `action="run_now"` succeeds, always inform the user\n'
        "that the job runs asynchronously in the background and state where to check the result (`where_to_check`).\n\n"
        "Args:\n"
        f"    action: {action_desc}\n"
        f'    key: Job key (e.g. {key_examples_str}). Required except for `"list"`, `"get_cash_fallback_cap"`, `"set_cash_fallback_cap"`.{data_args_block}\n'
        '    scope: Optional scope for cash fallback daily cap (`"personal"` or `"company"`).\n'
        '    cap_usd: Optional non-negative USD daily cap for `action="set_cash_fallback_cap"` (`0` disables cash fallback for that subject).\n\n'
        "Returns:\n"
        f"    JSON object with job manifest/status (`on` | `off` | `partial` | `unknown`),{version_clause} async `run_now` dispatch details (`async`, `where_to_check`, `message`), or unattended cash fallback daily cap settings."
    )


def build_director_tools(
    *,
    role: str = "chief_of_staff",
    filesystem_backend: Any = None,
) -> list[BaseTool]:
    """Build tools for the Chief of Staff / Research Director and Dalton automation scheduling."""

    @tool("dalton_coverage_board")
    async def dalton_coverage_board(
        config: RunnableConfig = None,
    ) -> str:
        """Read the cross-company Dalton coverage board, budget snapshot, and ranked task candidates.

        Returns:
            JSON string with `date`, `tz`, `budget`, `companies`, `candidates`, and `est_cost_by_kind`.
            When `coverage_units.enabled` is on it ALSO carries `units`: every registered coverage
            unit (sector and company) with `readable` / `delegatable` / `auto_tracked` flags, sector
            members and each member's `workspace_created`; `companies` keeps its exact shape either way.
        """
        from src.dalton.access_tiers import is_internal_or_admin
        from src.dalton.settings import is_coverage_units_enabled

        configurable = (config or {}).get("configurable") or {}
        user_id = str(configurable.get("user_id") or "").strip()
        if not user_id:
            raise ValueError("user_id is required")
        if is_coverage_units_enabled() and not await is_internal_or_admin(user_id):
            return json.dumps(
                {
                    "ok": False,
                    "error": "forbidden",
                    "message": "仅内部成员或管理员可查看覆盖看板。",
                },
                ensure_ascii=False,
            )
        board = await build_coverage_board(user_id=user_id)
        return json.dumps(board, ensure_ascii=False, default=str)

    @tool("dalton_record_plan")
    async def dalton_record_plan(
        dispatches: list[dict[str, Any]],
        skipped: list[dict[str, Any]] | None = None,
        pm_attention: list[dict[str, Any]] | None = None,
        plan_date: str | None = None,
        config: RunnableConfig = None,
    ) -> str:
        """Record the Research Director's daily dispatch plan into Postgres and write `dalton/plans/<date>.md`.

        Refuses the plan if total `est_usd` across `dispatches` exceeds today's allocatable budget
        (`remaining_usd - reserve_for_events_usd`), or if any dispatch omits `decision_impact`
        (which decision changes when the task is resolved, e.g. `stance`, `actionability`, or position size).

        Args:
            dispatches: List of selected tasks (`{ticker, workspace_id, task, kind, est_usd, decision_impact, why}`), where `decision_impact` states which decision changes when resolved.
            skipped: List of deferred tasks (`{ticker, task, reason}`).
            pm_attention: List of items awaiting PM review (`{ticker, what}`).
            plan_date: Optional ISO date string (`YYYY-MM-DD`); defaults to today.
        """
        configurable = (config or {}).get("configurable") or {}
        user_id = str(configurable.get("user_id") or "").strip()
        if not user_id:
            raise ValueError("user_id is required")
        for d in dispatches or []:
            if isinstance(d, dict) and ("workspace_id" in d or d.get("workspace_id")):
                await verify_workspace_access(str(d.get("workspace_id") or ""), user_id)
            if isinstance(d, dict):
                if not resolve_decision_impact(d):
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "missing_decision_impact",
                            "message": (
                                f"派单任务（{d.get('ticker') or '-'}：{d.get('task') or '-'}）未写明"
                                "“这个问题解决后会改变哪个决定”（`decision_impact` / `why`），"
                                "例如是否改变方向（`stance`）、可执行度（`actionability`）或仓位；没有就不排。"
                            ),
                        },
                        ensure_ascii=False,
                    )
        board = await build_coverage_board(user_id=user_id)
        budget = board.get("budget") or {}
        cap_usd = float(budget.get("cap_usd") or 0.0)
        allocatable = float(budget.get("allocatable_usd") or 0.0)
        planned_usd = round(
            sum(float(d.get("est_usd") or 0.0) for d in (dispatches or []) if isinstance(d, dict)),
            2,
        )
        if cap_usd > 0 and planned_usd > allocatable + 1e-6:
            return json.dumps(
                {
                    "ok": False,
                    "error": "plan_exceeds_budget",
                    "message": (
                        f"计划总花费 ${planned_usd:.2f} 超出今日可分配额度 ${allocatable:.2f} "
                        f"（剩余 ${float(budget.get('remaining_usd') or 0.0):.2f} − 事件预留 ${float(budget.get('reserve_for_events_usd') or 0.0):.2f}）。请缩减派单列表。"
                    ),
                    "planned_usd": planned_usd,
                    "allocatable_usd": allocatable,
                },
                ensure_ascii=False,
            )

        p_date = plan_date or board.get("date") or date.today().isoformat()
        configurable = (config or {}).get("configurable") or {}
        thread_id = configurable.get("thread_id")

        board_snap = {
            "user_id": user_id,
            "companies_count": len(board.get("companies") or []),
            "candidates": board.get("candidates") or [],
        }

        saved = await plans_db.upsert_daily_plan(
            user_id=user_id,
            plan_date=p_date,
            budget_snapshot=budget,
            board_snapshot=board_snap,
            dispatches=dispatches or [],
            skipped=skipped or [],
            pm_attention=pm_attention if pm_attention is not None else (board.get("pm_handoffs") or []),
            director_thread_id=str(thread_id) if thread_id else None,
        )

        md_text = _render_daily_plan_markdown(
            plan_date=str(p_date),
            budget=budget,
            dispatches=dispatches or [],
            skipped=skipped or [],
            pm_attention=pm_attention if pm_attention is not None else (board.get("pm_handoffs") or []),
        )
        plan_rel_path = f"dalton/plans/{p_date}.md"
        if filesystem_backend is not None:
            try:
                if hasattr(filesystem_backend, "awrite"):
                    await filesystem_backend.awrite(plan_rel_path, md_text)
                elif hasattr(filesystem_backend, "write"):
                    filesystem_backend.write(plan_rel_path, md_text)
            except Exception as e:
                logger.warning("[DALTON_DIRECTOR] write plan markdown failed: %s", e)

        return json.dumps(
            {
                "ok": True,
                "plan_date": str(p_date),
                "planned_usd": planned_usd,
                "allocatable_usd": allocatable,
                "dispatches_count": len(dispatches or []),
                "plan_file": plan_rel_path,
                "plan_markdown": md_text,
                "saved_at": str(saved.get("created_at") or ""),
            },
            ensure_ascii=False,
            default=str,
        )

    @tool("dalton_cross_unit_request")
    async def dalton_cross_unit_request(
        action: str,
        request_id: str | None = None,
        question: str | None = None,
        sector_workspace_id: str | None = None,
        sector_unit_id: str | None = None,
        target_workspace_id: str | None = None,
        evidence_needed: list[str] | None = None,
        completion_condition: str | None = None,
        status: str | None = None,
        dispatch_thread_id: str | None = None,
        result: list[dict[str, Any]] | None = None,
        limit: int = 20,
        cursor: list[str] | None = None,
        config: RunnableConfig = None,
    ) -> str:
        """Track cross-layer research requests between a sector workspace and company workspaces.

        The sector analyst reports a structured evidence request (target unit, question, evidence
        needed, completion condition); you persist it here (`action="create"`), dispatch it to the
        company analyst with `delegate_to_analyst(report_back=True)` yourself, record the dispatch
        (`action="update"`, `status="dispatched"`, `dispatch_thread_id=...`), and when the report
        comes back record the outcome (`status="fulfilled"`, `result=[{...}]` with completion state,
        knowledge doc versions, artifact refs) before handing the result to the sector thread.
        A dispatch that fails, is stopped, or lacks permission becomes `status="gap"` and STAYS
        visible as a deficiency until re-dispatched or cancelled — never silently dropped.
        `action="retry"` re-fires YOUR pending linkage gaps (`kind="linkage_retry"`, auto-recorded
        when a cross-unit linkage could not be written to the target agenda). Retries run from this
        Home thread with backend=None; the target's next turn start applies the pending agenda file,
        so there is no conflict with its own end-of-turn reconcile. On update the MERGED
        target/thread/status is validated, not just the newly passed fields. Dispatching still goes
        through `delegate_to_analyst`; this tool only persists the dependency. Association ownership
        is validated: `sector_unit_id` must be your own or a readable sector unit; `target_workspace_id`
        a workspace you may delegate to; and `dispatch_thread_id` a thread that actually belongs to
        that target workspace.

        Args:
            action: `"create"` | `"list"` | `"update"` | `"retry"`.
            limit: Batch size for `"retry"` (oldest gaps first; the response reports `remaining`).
            cursor: Keyset cursor for `"retry"` paging — pass the previous call's `next_cursor`
                (a `[created_at, request_id]` pair) so rows that stay `skipped_no_access` don't block
                later recoverable ones; omit it to start from the oldest gap.
            request_id: Request UUID (required for `"update"`).
            question: The research question to answer (required for `"create"`).
            sector_workspace_id: Reporting sector workspace UUID.
            sector_unit_id: Reporting sector coverage unit UUID (must be yours or readable).
            target_workspace_id: Company workspace the request is dispatched to (must be delegatable).
            evidence_needed: Evidence items the company should collect (list of strings).
            completion_condition: What counts as done.
            status: `"open"` | `"dispatched"` | `"fulfilled"` | `"gap"` | `"cancelled"`.
            dispatch_thread_id: The delegate_to_analyst thread id (required when marking dispatched, unless already set; must belong to the target workspace).
            result: Report outcome entries: completion state, knowledge doc + version refs, artifact refs.

        Returns:
            JSON object with `ok` and the created/updated/listed request rows.
        """
        configurable = (config or {}).get("configurable") or {}
        user_id = str(configurable.get("user_id") or "").strip()
        if not user_id:
            raise ValueError("user_id is required")

        from src.dalton.database import coverage_units as cu_db
        from src.dalton.database import cross_unit_requests as cur_db

        async def _verify_sector_unit(raw_unit_id: str) -> None:
            """codex r1 #11：sector_unit_id 必须是本人的，或其工作区可读的 sector 单元。"""
            clean = str(raw_unit_id or "").strip()
            if not clean:
                return
            unit = await cu_db.get_coverage_unit(clean)
            if unit is None or str(unit.get("kind") or "") != "sector":
                raise _InputRefused(
                    "invalid_sector_unit",
                    f"sector_unit_id={clean} 不是已登记的 sector 覆盖单元。",
                )
            if str(unit.get("owner_user_id") or "") != user_id:
                bound_ws = str(unit.get("workspace_id") or "").strip()
                if not bound_ws:
                    raise _InputRefused(
                        "invalid_sector_unit",
                        f"sector 单元 {clean} 属于他人且未绑定工作区，无法核实访问权。",
                    )
                await verify_workspace_access(bound_ws, user_id, need="read")

        async def _verify_dispatch_thread(raw_thread_id: str, effective_target: str) -> None:
            """codex r1 #11：dispatch_thread_id 必须是确实属于目标工作区的线程。"""
            from src.server.database.conversation.threads_read import get_thread_by_id

            thread = await get_thread_by_id(str(raw_thread_id).strip())
            if thread is None or str(thread.get("workspace_id") or "") != str(
                effective_target
            ):
                raise _InputRefused(
                    "invalid_dispatch_thread",
                    f"dispatch_thread_id={raw_thread_id} 不存在，或不属于目标工作区 {effective_target}。",
                )

        act = str(action or "").strip().lower()
        try:
            if act == "create":
                if not str(question or "").strip():
                    return json.dumps(
                        {"ok": False, "error": "invalid_input",
                         "message": "action=create 需要非空 question（结构化取证问题）。"},
                        ensure_ascii=False,
                    )
                if sector_workspace_id and str(sector_workspace_id).strip():
                    await verify_workspace_access(
                        str(sector_workspace_id).strip(), user_id, need="read"
                    )
                await _verify_sector_unit(sector_unit_id or "")
                if target_workspace_id and str(target_workspace_id).strip():
                    # 目标必须是调用者有权委派的工作区（codex r1 #11）
                    await verify_workspace_access(
                        str(target_workspace_id).strip(), user_id,
                        need="write", channel="cos",
                    )
                row = await cur_db.insert_request(
                    owner_user_id=user_id,
                    question=str(question or ""),
                    sector_unit_id=sector_unit_id,
                    sector_workspace_id=sector_workspace_id,
                    target_workspace_id=target_workspace_id,
                    evidence_needed=[
                        {"what": str(e)} for e in (evidence_needed or []) if str(e or "").strip()
                    ],
                    completion_condition=completion_condition or "",
                )
                return json.dumps({"ok": True, "request": row}, ensure_ascii=False, default=str)

            if act == "list":
                clean_status = str(status or "").strip() or None
                rows = await cur_db.list_requests(user_id, status=clean_status)
                counts: dict[str, int] = {}
                for r in rows:
                    counts[str(r.get("status"))] = counts.get(str(r.get("status")), 0) + 1
                return json.dumps(
                    {"ok": True, "requests": rows, "status_counts": counts},
                    ensure_ascii=False,
                    default=str,
                )

            if act == "update":
                rid = str(request_id or "").strip()
                if not rid:
                    return json.dumps(
                        {"ok": False, "error": "missing_request_id",
                         "message": "action=update 需要 request_id。"},
                        ensure_ascii=False,
                    )
                existing = await cur_db.get_request(rid, user_id)
                if existing is None:
                    return json.dumps(
                        {"ok": False, "error": "request_not_found",
                         "message": f"未找到属于当前用户的跨层请求 {rid}。"},
                        ensure_ascii=False,
                    )
                clean_status = str(status or "").strip() or None
                new_target = (
                    str(target_workspace_id).strip()
                    if target_workspace_id and str(target_workspace_id).strip()
                    else ""
                )
                new_thread = (
                    str(dispatch_thread_id).strip()
                    if dispatch_thread_id and str(dispatch_thread_id).strip()
                    else ""
                )
                # codex r2 #5：校验【合并后的有效值】，不是只看本次传入——
                # 保留旧行的 target/thread 时同样要过归属检查。
                eff_target = new_target or str(existing.get("target_workspace_id") or "")
                eff_thread = new_thread or str(existing.get("dispatch_thread_id") or "")
                eff_status = clean_status or str(existing.get("status") or "")
                # 仅当本次更新涉及派单关联（换目标 / 绑线程 / 标 dispatched）时
                # 做全量校验；fulfilled/cancelled/gap 的收尾记账不因历史权限
                # 变化被卡死。
                touches_dispatch = bool(new_target or new_thread or clean_status == "dispatched")
                if touches_dispatch:
                    if eff_target:
                        await verify_workspace_access(
                            eff_target, user_id, need="write", channel="cos"
                        )
                    if eff_thread:
                        if not eff_target:
                            return json.dumps(
                                {"ok": False, "error": "missing_target",
                                 "message": "绑定 dispatch_thread_id 前必须先指定目标工作区（本次传入或请求行已有）。"},
                                ensure_ascii=False,
                            )
                        await _verify_dispatch_thread(eff_thread, eff_target)
                    if eff_status == "dispatched" and not eff_thread:
                        return json.dumps(
                            {"ok": False, "error": "missing_dispatch_thread",
                             "message": "标记 dispatched 时必须同时提供 dispatch_thread_id（delegate_to_analyst 返回的线程 id）。"},
                            ensure_ascii=False,
                        )
                if clean_status == "fulfilled" and not (
                    result or (existing.get("result") or [])
                ):
                    return json.dumps(
                        {"ok": False, "error": "missing_result",
                         "message": "标记 fulfilled 时必须提供 result（完成状态、知识版本与产物引用）。"},
                        ensure_ascii=False,
                    )
                # Tool-level omitted args mean "leave unchanged" — only fields
                # the caller actually passed reach the DB layer.
                update_kwargs: dict[str, Any] = {"status": clean_status}
                if new_target:
                    update_kwargs["target_workspace_id"] = new_target
                if new_thread:
                    update_kwargs["dispatch_thread_id"] = new_thread
                if result:
                    update_kwargs["result"] = [
                        r if isinstance(r, dict) else {"note": str(r)} for r in result
                    ]
                row = await cur_db.update_request(rid, user_id, **update_kwargs)
                return json.dumps({"ok": True, "request": row}, ensure_ascii=False, default=str)

            if act == "retry":
                from src.dalton.knowledge.cross_unit import retry_linkage_rows

                retry_target = (
                    str(target_workspace_id).strip()
                    if target_workspace_id and str(target_workspace_id).strip()
                    else None
                )
                try:
                    batch_limit = max(1, min(int(limit or 20), 100))
                except (TypeError, ValueError):
                    batch_limit = 20
                parsed_cursor: tuple[str, str] | None = None
                if cursor:
                    if not isinstance(cursor, (list, tuple)) or len(cursor) != 2:
                        return json.dumps(
                            {"ok": False, "error": "invalid_cursor",
                             "message": "cursor 必须是上一次返回的 next_cursor（[created_at, request_id] 两个元素）。"},
                            ensure_ascii=False,
                        )
                    parsed_cursor = (str(cursor[0]), str(cursor[1]))
                # 从 Home 线程发起：写入目标 agenda 用 backend=None，目标工作区
                # 下一回合开始由 apply_pending 落盘（先于它自己回合末的
                # detect_direct_edits，不会误判为直接编辑）。
                outcome = await retry_linkage_rows(
                    user_id,
                    target_workspace_id=retry_target,
                    limit=batch_limit,
                    cursor=parsed_cursor,
                )
                next_cursor = outcome.get("next_cursor")
                return json.dumps(
                    {
                        "ok": True,
                        "results": outcome.get("results"),
                        "remaining": outcome.get("remaining"),
                        "next_cursor": list(next_cursor) if next_cursor else None,
                    },
                    ensure_ascii=False,
                    default=str,
                )

            return json.dumps(
                {"ok": False, "error": "invalid_action",
                 "message": f"不支持的 action `{action}`，仅支持 create、list、update、retry。"},
                ensure_ascii=False,
            )
        except HTTPException:
            raise
        except _InputRefused as refused:
            return json.dumps(
                {"ok": False, "error": refused.code, "message": str(refused)},
                ensure_ascii=False,
            )
        except ValueError as e:
            return json.dumps({"ok": False, "error": "invalid_input", "message": str(e)},
                              ensure_ascii=False)
        except Exception as e:
            logger.warning("[DALTON_DIRECTOR] dalton_cross_unit_request fallback: %s", e)
            return json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False)

    @tool("dalton_coverage_unit")
    async def dalton_coverage_unit(
        action: str,
        kind: str | None = None,
        slug: str | None = None,
        display_name: str | None = None,
        ticker: str | None = None,
        research_tz: str | None = None,
        unit_id: str | None = None,
        workspace_id: str | None = None,
        include_archived: bool = False,
        config: RunnableConfig = None,
    ) -> str:
        """Register, bind, unbind, archive, or list team coverage units.

        Reach for this when the user starts covering a new sector or company: register the
        unit (`action="register"`, optionally with `workspace_id`), bind an unbound unit to a
        writable non-Home workspace (`action="bind"` — Phase 1 does not support rebinding a bound
        unit to a different workspace; unbind first), unbind (`action="unbind"`), archive
        (`action="archive"`), or check existing units (`action="list"`). Only internal/admin
        members may call this.
        A sector unit never takes a `ticker` (refused); a company unit's ticker is normalized.
        One workspace holds at most one active unit, and one `(kind, slug)` / `ticker_key`
        is globally unique across active units. Before `unbind` or `archive` on a bound unit,
        disable tracking first so no managed tasks (`active`/`executing`) or unstarted
        executions (`pending`/`waiting`) remain active.

        Args:
            action: `"register"` | `"bind"` | `"unbind"` | `"archive"` | `"list"`.
            kind: `"sector"` or `"company"` (register only).
            slug: Stable lowercase slug, 1-64 chars of `[a-z0-9._-]` (e.g. `ai-infrastructure`); globally unique per kind among active units (register only).
            display_name: Human-readable name; defaults to the slug (register only).
            ticker: Company ticker (e.g. `"NVDA"`); must be omitted for a sector.
            research_tz: IANA zone for the unit's agenda due-times (register only).
            unit_id: The unit UUID (bind/unbind/archive).
            workspace_id: Writable non-Home workspace UUID (optional on register; required on bind).
            include_archived: Include archived rows in `"list"`.

        Returns:
            JSON with `ok`; success carries the unit row (`unit`, or `units` for `"list"`),
            failure a stable `error` code with `message`.
        """
        from src.dalton.access_tiers import is_internal_or_admin

        configurable = (config or {}).get("configurable") or {}
        user_id = str(configurable.get("user_id") or "").strip()
        if not user_id:
            raise ValueError("user_id is required")

        if not await is_internal_or_admin(user_id):
            return json.dumps(
                {
                    "ok": False,
                    "error": "forbidden",
                    "message": "仅内部成员或管理员可访问覆盖单元。",
                },
                ensure_ascii=False,
            )

        act = str(action or "").strip().lower()
        if act not in {"register", "bind", "unbind", "archive", "list"}:
            return json.dumps(
                {
                    "ok": False,
                    "error": "invalid_action",
                    "message": (
                        f"不支持的 action `{action}`，仅支持 register、bind、unbind、"
                        "archive、list。"
                    ),
                },
                ensure_ascii=False,
            )
        # 挂载点已按开关门控；这里再挡一次，防的是开关翻转后残留的已建工具实例。
        if not is_coverage_units_enabled():
            return json.dumps(
                {
                    "ok": False,
                    "error": "coverage_units_disabled",
                    "message": "coverage_units.enabled 未开启，覆盖单元登记表不可写。",
                },
                ensure_ascii=False,
            )

        try:
            if act == "register":
                if not str(slug or "").strip():
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "missing_slug",
                            "message": "action=register 需要非空 slug（小写字母/数字与 . _ -，如 ai-infrastructure）。",
                        },
                        ensure_ascii=False,
                    )
                reg_kwargs: dict[str, Any] = {
                    "kind": str(kind or ""),
                    "slug": str(slug),
                    "display_name": str(display_name or ""),
                    "ticker": ticker,
                    "research_tz": research_tz,
                }
                if workspace_id is not None and str(workspace_id).strip():
                    reg_kwargs["workspace_id"] = str(workspace_id).strip()
                row = await register_coverage_unit(user_id, **reg_kwargs)
                return json.dumps({"ok": True, "unit": row}, ensure_ascii=False, default=str)

            if act == "bind":
                clean_unit = str(unit_id or "").strip()
                clean_ws = str(workspace_id or "").strip()
                if not clean_unit or not clean_ws:
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "missing_target",
                            "message": "action=bind 需要同时提供 unit_id 与 workspace_id。",
                        },
                        ensure_ascii=False,
                    )
                row = await bind_coverage_unit_workspace(clean_unit, clean_ws, user_id)
                out: dict[str, Any] = {"ok": True, "unit": row}
                if str(row.get("kind") or "") == "sector":
                    vis_ws = str(row.get("workspace_id") or "").strip()
                    ws_desc = f"工作区 {vis_ws}" if vis_ws else "目标工作区"
                    out["hint"] = (
                        f"行业单元 {row.get('slug')} 已绑定{ws_desc}。"
                        "建议向该工作区委派 dalton-init-sector 技能初始化行业知识层（用户不需要时可跳过）。"
                    )
                return json.dumps(out, ensure_ascii=False, default=str)

            if act == "unbind":
                row = await unbind_coverage_unit_workspace(str(unit_id or ""), user_id)
                return json.dumps({"ok": True, "unit": row}, ensure_ascii=False, default=str)

            if act == "archive":
                row = await archive_coverage_unit(str(unit_id or ""), user_id)
                return json.dumps({"ok": True, "unit": row}, ensure_ascii=False, default=str)

            from src.dalton.coverage.units import clear_unreadable_unit_identity

            rows = await get_registered_units(user_id, include_archived=include_archived)
            filtered_rows: list[dict[str, Any]] = []
            for r in rows:
                entry = dict(r)
                ws_val = str(entry.get("workspace_id") or "").strip()
                if ws_val:
                    try:
                        await verify_workspace_access(
                            ws_val, user_id, channel="web", need="read"
                        )
                        entry["readable"] = True
                    except HTTPException:
                        clear_unreadable_unit_identity(entry)
                        entry["readable"] = False
                else:
                    entry["readable"] = True
                filtered_rows.append(entry)
            return json.dumps(
                {"ok": True, "units": filtered_rows}, ensure_ascii=False, default=str
            )
        except ValueError as e:
            detail = coverage_unit_error_detail(e)
            return json.dumps({"ok": False, **detail}, ensure_ascii=False, default=str)

    @tool("dalton_agenda_note")
    async def dalton_agenda_note(
        workspace_id: str,
        question: str,
        value: str = "high",
        urgency: str = "this_week",
        why: str = "",
        ticker: str | None = None,
        config: RunnableConfig = None,
    ) -> str:
        """Append a PM/Director priority question directly to a company's `agenda` document (`origin='pm'`).

        Does not wake the company's sandbox, saving tokens for simple agenda updates.

        Args:
            workspace_id: Target company's workspace UUID.
            question: The research question or priority focus from PM/Director.
            value: "high" | "medium" | "low".
            urgency: "overdue" | "today" | "this_week" | "this_quarter" | "later".
            why: Context or rationale for adding this question.
            ticker: Optional ticker symbol (e.g. "AMZN").
        """
        configurable = (config or {}).get("configurable") or {}
        user_id = str(configurable.get("user_id") or "").strip()
        if not user_id:
            raise ValueError("user_id is required")
        await verify_workspace_access(workspace_id, user_id, need="write", channel="cos")
        try:
            from src.dalton.database.knowledge import latest_version
            from src.dalton.knowledge.service import apply_update

            latest = await latest_version(workspace_id, "agenda")
            base_ver = int(latest["version_no"]) if latest else None
            urg_norm = {
                "overdue": "now",
                "today": "now",
                "now": "now",
                "this_week": "this_week",
                "this_quarter": "this_quarter",
                "later": "someday",
                "someday": "someday",
            }.get(str(urgency or "this_week").strip().lower(), "this_week")
            res = await apply_update(
                user_id=user_id,
                workspace_id=workspace_id,
                doc_key="agenda",
                ops=[
                    {
                        "op": "append_item",
                        "path": "/open_questions",
                        "value": {
                            "question": question,
                            "value": value if value in ("high", "medium", "low") else "high",
                            "urgency": urg_norm,
                            "origin": "pm",
                            "owner": "pm",
                            "status": "open",
                            "why": why or "PM 经研究总监追加",
                        },
                    }
                ],
                reason="PM 经研究总监追加",
                base_version=base_ver,
                source="tool",
                backend=None,
                thread_id=str(configurable.get("thread_id")) if configurable.get("thread_id") else None,
            )
            return json.dumps(res, ensure_ascii=False, default=str)
        except HTTPException:
            raise
        except Exception as e:
            logger.warning("[DALTON_DIRECTOR] dalton_agenda_note fallback: %s", e)
            return json.dumps(
                {"ok": False, "error": str(e)},
                ensure_ascii=False,
            )

    @tool("dalton_watch_event")
    async def dalton_watch_event(
        workspace_id: str,
        type: str | None = None,
        date: str | None = _UNSET_DATE,
        date_status: str | None = None,
        note: str | None = None,
        source: str | None = None,
        plan: str | None = None,
        event_id: str | None = None,
        config: RunnableConfig = None,
    ) -> str:
        """Upsert a watch/catalyst event into a company's `agenda` document (`/watch/events`).

        Updates the item matching `event_id` when passed (returning an error if `event_id` does not
        exist); otherwise matches an existing event with the same `type` and leading fiscal quarter
        identifier in `note` (e.g. `FY26Q3`), or appends a new `W<N>` item. On update, any omitted
        fields keep their existing values; on create, `date_status` must be explicitly provided.
        Preserves the previous date in `note` when rescheduling (e.g. `原 10/27，改期`).
        On validation failure, the returned message includes the expected schema structure
        (失败时返回的信息里带有期望结构，照着补齐再提交).
        Creates a minimal `agenda` document with the event when none exists yet (no separate
        `knowledge_update` call needed for the first event).
        Does not wake the company's sandbox.

        Args:
            workspace_id: Target company's workspace UUID.
            type: "earnings" | "filing" | "guidance_update" | "investor_day" | "regulatory" | "product" | "macro" | "other".
            date: Event ISO date (`YYYY-MM-DD`) or null; omit on update to keep existing date.
            date_status: "confirmed" | "estimated" | "unknown" (required when creating a new event).
            note: Event summary starting with fiscal quarter for earnings (e.g. "FY26Q3 财报 · 盘后 16:00 ET · 电话会 16:30").
            source: Official source URL or description.
            plan: Planned automation task names (e.g. "T-3 dalton-googl-earn-fy26q3-tm3 / T0 … / T+1 …").
            event_id: Optional existing event ID (`W1`, `W2`, ...).
        """
        configurable = (config or {}).get("configurable") or {}
        user_id = str(configurable.get("user_id") or "").strip()
        if not user_id:
            raise ValueError("user_id is required")
        from src.dalton.settings import is_dalton_auth_enabled
        from src.dalton.sharing import ColleagueAccessRevokedError

        access_channel = "cos"
        try:
            await verify_workspace_access(workspace_id, user_id, need="write", channel="cos")
        except HTTPException as exc:
            if exc.status_code not in (403, 404) or not is_dalton_auth_enabled():
                raise
            try:
                await verify_workspace_access(workspace_id, user_id, need="write", channel="web")
            except ColleagueAccessRevokedError as rev_exc:
                raise HTTPException(status_code=403, detail=str(rev_exc)) from rev_exc
            access_channel = "web"
        try:
            from src.dalton.database import knowledge as db_knowledge
            from src.dalton.knowledge import service as knowledge_service
            from src.dalton.knowledge.ops import next_item_id

            async def _attempt() -> tuple[dict[str, Any], bool]:
                """One read-match-write pass. Returns ``(apply_update result, was_first_write)``.

                On a workspace with no agenda yet the pass is a single ``create``
                whose value carries the event inline — ``apply_ops`` accepts only a
                lone create op against an empty base, and the schema's required
                top-level fields (``schema_version``/``as_of``/…) are filled by
                ``_ensure_nested_ids_and_defaults``, so the minimal create value is
                just ``{"watch": {"events": [event]}}``.
                """
                latest = await db_knowledge.latest_version(workspace_id, "agenda")
                base_ver = int(latest["version_no"]) if latest else None
                content = (latest.get("content") or {}) if isinstance(latest, dict) else {}
                watch_block = content.get("watch") if isinstance(content.get("watch"), dict) else {}
                existing_events = [
                    ev for ev in (watch_block.get("events") or []) if isinstance(ev, dict)
                ]

                clean_event_id = str(event_id or "").strip()
                matched_ev: dict[str, Any] | None = None
                match_type = str(type).strip() if (type is not None and str(type).strip()) else "earnings"
                if clean_event_id:
                    matched_ev = next(
                        (ev for ev in existing_events if str(ev.get("id") or "") == clean_event_id),
                        None,
                    )
                    if matched_ev is None:
                        return {
                            "ok": False,
                            "error": "event_not_found",
                            "event_id": clean_event_id,
                            "message": f"agenda.watch.events 中不存在 event_id={clean_event_id!r} 的事件，无法按该 ID 更新。",
                        }, False
                    target_id = clean_event_id
                else:
                    q_prefix = _extract_quarter_prefix(note)
                    if q_prefix:
                        matched_ev = next(
                            (
                                ev
                                for ev in existing_events
                                if str(ev.get("type") or "") == match_type
                                and _extract_quarter_prefix(ev.get("note")) == q_prefix
                            ),
                            None,
                        )
                    if matched_ev is not None and matched_ev.get("id"):
                        target_id = str(matched_ev["id"])
                    else:
                        target_id = next_item_id("events", existing_events)

                date_status_provided = date_status is not None and str(date_status).strip() != ""
                if matched_ev is None and not date_status_provided:
                    return {
                        "ok": False,
                        "error": "missing_date_status",
                        "message": "新增监控事件时必须显式传入 date_status（'confirmed' | 'estimated' | 'unknown'）。",
                    }, latest is None

                if date == _UNSET_DATE:
                    clean_date = matched_ev.get("date") if matched_ev is not None else None
                else:
                    clean_date = str(date).strip() if (date is not None and str(date).strip()) else None

                eff_type = (
                    str(type).strip()
                    if (type is not None and str(type).strip())
                    else (str(matched_ev.get("type") or "earnings") if matched_ev is not None else "earnings")
                )
                eff_date_status = (
                    str(date_status).strip()
                    if date_status_provided
                    else str(matched_ev.get("date_status") or "confirmed")
                )

                eff_note = note if note is not None else (matched_ev.get("note") if matched_ev else None)
                if matched_ev is not None:
                    old_date = str(matched_ev.get("date") or "").strip()
                    if old_date and clean_date and old_date != clean_date:
                        eff_note = _format_rescheduled_note(eff_note, old_date, clean_date)

                event_obj: dict[str, Any] = {
                    "id": target_id,
                    "type": eff_type,
                    "date": clean_date,
                    "date_status": eff_date_status,
                }
                if eff_note is not None or (matched_ev is not None and "note" in matched_ev):
                    event_obj["note"] = eff_note

                if source is not None and str(source).strip():
                    event_obj["source"] = str(source).strip()
                elif source is None and matched_ev is not None and matched_ev.get("source"):
                    event_obj["source"] = str(matched_ev["source"])

                if plan is not None and str(plan).strip():
                    event_obj["plan"] = str(plan).strip()
                elif (
                    plan is None
                    and matched_ev is not None
                    and matched_ev.get("plan")
                    and event_obj["date_status"] != "estimated"
                ):
                    event_obj["plan"] = str(matched_ev["plan"])

                first_write = latest is None
                if first_write:
                    ops: list[dict[str, Any]] = [
                        {"op": "create", "value": {"watch": {"events": [event_obj]}}}
                    ]
                else:
                    ops = [
                        {
                            "op": "upsert_item",
                            "path": "/watch/events",
                            "value": event_obj,
                        }
                    ]
                    if matched_ev is not None and "plan" in matched_ev and "plan" not in event_obj:
                        ops.append({"op": "remove", "path": f"/watch/events/{target_id}/plan"})

                reason_str = (
                    f"更新议程监控事件 {target_id}"
                    if matched_ev is not None
                    else f"新增议程监控事件 {target_id}" + ("（首建 agenda）" if first_write else "")
                )
                apply_kwargs: dict[str, Any] = {
                    "user_id": user_id,
                    "workspace_id": workspace_id,
                    "doc_key": "agenda",
                    "ops": ops,
                    "reason": reason_str,
                    "base_version": base_ver,
                    "source": "tool",
                    "backend": None,
                    "thread_id": str(configurable.get("thread_id")) if configurable.get("thread_id") else None,
                }
                if access_channel != "cos":
                    apply_kwargs["access_channel"] = access_channel
                res = await knowledge_service.apply_update(**apply_kwargs)
                if isinstance(res, dict):
                    if res.get("ok"):
                        res["event_id"] = target_id
                        res["action"] = "updated" if matched_ev is not None else "created"
                        res["event"] = event_obj
                    elif res.get("error") not in ("event_not_found", "missing_date_status"):
                        problems = res.get("problems") or [{"path": "/watch/events/0"}]
                        expected = knowledge_service._format_expected_structures("agenda", problems)
                        if expected:
                            res.setdefault("expected_structure", expected)
                            msg = str(res.get("message") or "")
                            if "Expected structure" not in msg:
                                res["message"] = f"{msg}\n\n{expected}".strip()
                return res, first_write

            res, first_write = await _attempt()
            # 并发首写：两个调用同时建 agenda 时，输掉的一方在这里重读最新版本，
            # 按普通 upsert 重试一次；再失败就把冲突原样交回。
            if (
                first_write
                and isinstance(res, dict)
                and res.get("error") == "version_conflict"
            ):
                res, _ = await _attempt()
            return json.dumps(res, ensure_ascii=False, default=str)
        except HTTPException:
            raise
        except Exception as e:
            logger.warning("[DALTON_DIRECTOR] dalton_watch_event fallback: %s", e)
            return json.dumps(
                {"ok": False, "error": str(e)},
                ensure_ascii=False,
            )

    @tool("dalton_resolve_signals")
    async def dalton_resolve_signals(
        signal_keys: list[str] | str | None = None,
        probe: str | None = None,
        note: str = "",
        signal_id: str | list[str] | None = None,
        config: RunnableConfig = None,
    ) -> str:
        """Resolve wake signals in the caller's own Home workspace (`dalton_signals`).

        Only resolves signals belonging to the caller's own Home workspace (`resolved_by='cos:<thread_id>'`).
        When resolving by `signal_keys`, `probe` (e.g. `"calendar"`, `"director"`) is required so only
        signals matching both `probe` and `signal_key` are closed; `probe` may be omitted when resolving
        solely by `signal_id` (UUID). Merges `note` as `resolution_note` into the signal's payload.

        Args:
            signal_keys: List of signal keys (e.g. `["weekly:2026-W43"]`) or signal UUIDs to close.
            probe: Signal probe source (e.g. `"calendar"`, `"director"`). Required when resolving by `signal_keys`.
            note: One-sentence summary of how the wake signal was handled (saved to `payload.resolution_note`).
            signal_id: Optional single signal UUID or list of signal UUIDs.
        """
        configurable = (config or {}).get("configurable") or {}
        user_id = str(configurable.get("user_id") or "").strip()
        if not user_id:
            raise ValueError("user_id is required")

        refs: list[str] = []
        for raw in (signal_keys, signal_id):
            if isinstance(raw, str):
                if raw.strip() and raw.strip() not in refs:
                    refs.append(raw.strip())
            elif isinstance(raw, (list, tuple, set)):
                for item in raw:
                    s = str(item or "").strip()
                    if s and s not in refs:
                        refs.append(s)

        clean_note = str(note or "").strip()
        clean_probe = str(probe or "").strip() or None
        if not refs:
            return json.dumps(
                {
                    "ok": False,
                    "resolved_count": 0,
                    "error": "empty_signal_keys",
                    "message": "未关闭任何信号（resolved_count=0）：请提供非空的 signal_keys 或 signal_id。",
                },
                ensure_ascii=False,
            )

        has_key_refs = any(watch_db._try_uuid(r) is None for r in refs)
        if has_key_refs and not clean_probe:
            return json.dumps(
                {
                    "ok": False,
                    "resolved_count": 0,
                    "error": "missing_probe",
                    "message": "按 signal_keys 关闭信号时必须传入 probe（例如 'calendar' 或 'director'）；仅按 signal_id (UUID) 关闭时可省略 probe。",
                },
                ensure_ascii=False,
            )

        home_ws_id = await resolve_caller_home_workspace_id(user_id)
        thread_id = str(configurable.get("thread_id") or "").strip()
        resolved_by = f"cos:{thread_id}" if thread_id else f"cos:{user_id}"

        try:
            resolved_count = int(
                await watch_db.resolve_signals(
                    refs,
                    workspace_id=home_ws_id,
                    probe=clean_probe,
                    resolved_by=resolved_by,
                    resolution_note=clean_note or None,
                )
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.warning("[DALTON_DIRECTOR] dalton_resolve_signals fallback: %s", e)
            return json.dumps(
                {"ok": False, "resolved_count": 0, "error": str(e)},
                ensure_ascii=False,
            )

        if resolved_count <= 0:
            return json.dumps(
                {
                    "ok": False,
                    "resolved_count": 0,
                    "workspace_id": home_ws_id,
                    "probe": clean_probe,
                    "resolved_by": resolved_by,
                    "signal_keys": refs,
                    "note": clean_note,
                    "message": (
                        f"未关闭任何信号（resolved_count=0）：probe={clean_probe!r}, signal_keys={refs} 在当前用户的 Home 工作区中未匹配到未关闭信号，"
                        "请检查 probe 或 signal_key 是否拼写错误、信号是否已关闭，或该信号是否属于其他工作区。"
                    ),
                },
                ensure_ascii=False,
            )

        return json.dumps(
            {
                "ok": True,
                "resolved_count": resolved_count,
                "workspace_id": home_ws_id,
                "probe": clean_probe,
                "resolved_by": resolved_by,
                "signal_keys": refs,
                "note": clean_note,
                "message": f"已关闭 {resolved_count} 条 Home 工作区信号（probe={clean_probe}, resolved_by={resolved_by}）：{clean_note}",
            },
            ensure_ascii=False,
        )

    @tool("dalton_publish_earnings_calendar")
    async def dalton_publish_earnings_calendar(
        config: RunnableConfig = None,
    ) -> str:
        """Publish the Home workspace's `dalton/earnings-calendar.json` to the server-side mirror.

        Call it from the Home (Research Director) thread as the LAST step of a
        `dalton-earnings-calendar` run, after Step 6 reconciliation: the sandbox cannot reach
        the mirror endpoint itself (`calendar_state.py publish` dials the backend over HTTP and
        fails there with Connection refused), so this server-side tool is the only publish path.
        Reads the ledger, validates it (entries keyed by ticker, valid statuses, ≤1 MB), stores
        it under the calling user, and returns the ledger's content hash. `dalton_check_done`
        for `dalton-earnings-calendar` requires this round's mirror to carry the CURRENT
        ledger's hash, so a ledger edited after publishing — or never published — reads as
        未完成. On `ok=false` fix the named cause and call again: `ledger_not_found` means the
        run has not written the ledger yet; `invalid_json` / `invalid_ledger` name the field to
        fix. Never tell the PM the calendar was published while `ok=false`.

        Returns:
            JSON `{ok, entries_count, reported_count, published_at, ledger_sha256}` on success; `{ok: false, error, message}` naming the cause otherwise.
        """
        configurable = (config or {}).get("configurable") or {}
        user_id = str(configurable.get("user_id") or "").strip()
        if not user_id:
            raise ValueError("user_id is required")

        ledger_rel_path = "dalton/earnings-calendar.json"
        if filesystem_backend is None:
            return json.dumps(
                {
                    "ok": False,
                    "error": "no_backend",
                    "message": f"当前没有可用的文件后端，读不到 Home 工作区的 {ledger_rel_path}，无法发布镜像。",
                },
                ensure_ascii=False,
            )
        try:
            raw = await filesystem_backend.aread_text(ledger_rel_path)
        except Exception as e:
            logger.warning("[DALTON_DIRECTOR] read ledger for publish failed: %s", e)
            return json.dumps(
                {
                    "ok": False,
                    "error": "read_failed",
                    "message": f"读取 {ledger_rel_path} 失败（{e}）；确认台账已写出后重试。",
                },
                ensure_ascii=False,
            )
        if raw is None:
            return json.dumps(
                {
                    "ok": False,
                    "error": "ledger_not_found",
                    "message": (
                        f"Home 工作区没有可读的 {ledger_rel_path}：本轮还没有写出财报日历台账。"
                        "先按 SKILL Step 5 用 calendar_state.py mark 更新台账，再回来发布。"
                    ),
                },
                ensure_ascii=False,
            )
        try:
            ledger = json.loads(raw)
        except ValueError as e:
            return json.dumps(
                {
                    "ok": False,
                    "error": "invalid_json",
                    "message": f"{ledger_rel_path} 不是合法 JSON（{e}）；修好文件再发布。",
                },
                ensure_ascii=False,
            )
        try:
            validated = validate_earnings_calendar_ledger(
                ledger, raw_bytes_len=len(raw.encode("utf-8"))
            )
        except ValueError as e:
            return json.dumps(
                {"ok": False, "error": "invalid_ledger", "message": str(e)},
                ensure_ascii=False,
            )
        try:
            result = await publish_user_earnings_calendar_mirror(
                user_id,
                validated,
                raw_bytes_len=len(raw.encode("utf-8")),
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.warning("[DALTON_DIRECTOR] publish earnings calendar failed: %s", e)
            return json.dumps(
                {"ok": False, "error": "publish_failed", "message": str(e)},
                ensure_ascii=False,
            )
        ledger_sha = canonical_ledger_sha256(validated)
        return json.dumps(
            {
                "ok": True,
                "entries_count": result.get("entries_count"),
                "reported_count": result.get("reported_count"),
                "published_at": result.get("published_at"),
                "ledger_sha256": ledger_sha,
                "message": (
                    f"已发布财报日历镜像（{result.get('entries_count')} 家待披露、"
                    f"{result.get('reported_count')} 家已披露），台账内容哈希 {ledger_sha}；"
                    "此后再改台账须重新发布，否则 dalton_check_done 记为不一致。"
                ),
            },
            ensure_ascii=False,
            default=str,
        )

    @tool("dalton_schedule_automation")
    async def dalton_schedule_automation(
        action: str,
        name: str | None = None,
        trigger_type: str = "cron",
        cron_expression: str | None = None,
        next_run_at: str | None = None,
        instruction: str | None = None,
        description: str | None = None,
        timezone_name: str | None = None,
        workspace_id: str | None = None,
        ticker: str | None = None,
        llm_model: str | None = None,
        reasoning_effort: str | None = None,
        config: RunnableConfig = None,
    ) -> str:
        """Create, update, pause, resume, or list Dalton (`dalton-*`) automations.

        Supports `cron` and `once` triggers only. For standard price tracking use
        `dalton_coverage_tracking`; for personal price alerts set `trigger_config`
        in `.agents/user/automations/*.json`.

        Args:
            action: "upsert", "pause", "resume", or "list".
            name: Automation name (must start with `dalton-`, e.g. `dalton-meta-watch`).
            trigger_type: "cron" or "once".
            cron_expression: Standard 5-field cron expression when trigger_type="cron".
            next_run_at: ISO 8601 datetime when trigger_type="once"; values without an offset use the automation's timezone.
            instruction: Prompt instruction executed when the automation fires.
            description: Short description of the automation.
            timezone_name: IANA timezone. Omit on create to use the deployment default; omit on update to keep the existing timezone.
            workspace_id: Workspace UUID used to place a new automation or locate an existing one in that workspace (does not move an existing automation; defaults to the current workspace in config).
            ticker: Optional company ticker for naming validation.
            llm_model: Optional model ID override. Omit on create to inherit the task owner's default model; omit on update to keep the current model; pass `""`, `"default"`, or `"clear"` to clear the override and inherit the owner's default. Cross-user edits accept system-catalog models only.
            reasoning_effort: Optional thinking effort override (`none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`). Omit on create to inherit user/model default; omit on update to keep the current value, or pass `""` / `"default"` to clear. Built-in Antigravity effort is determined by the task's model ID; change the model via `llm_model` or the automation's settings.
        """
        configurable = (config or {}).get("configurable") or {}
        user_id = str(configurable.get("user_id") or "").strip()
        if not user_id:
            raise ValueError("user_id is required")
        caller_ws_id = str(configurable.get("workspace_id") or "").strip() or None
        ws_id = workspace_id if workspace_id is not None else caller_ws_id
        if str(trigger_type or "").strip().lower() == "price":
            # This tool cannot pass a price condition, and the price monitor skips a task
            # without one, so refuse instead of saving a task that never fires.
            return json.dumps(
                {
                    "ok": False,
                    "error": "price_trigger_unsupported",
                    "message": "dalton_schedule_automation supports cron and once only. "
                    "Use dalton_coverage_tracking for standard price tracking, or set "
                    "trigger_config in .agents/user/automations/*.json for a personal price alert.",
                },
                ensure_ascii=False,
            )
        # Only the caller's own timezone goes down: the helper applies the default when
        # creating, and an update that names none keeps the task's stored timezone.
        tz = timezone_name or None

        spec: dict[str, Any] = {
            "action": action,
            "name": name,
            "trigger_type": trigger_type,
            "cron_expression": cron_expression,
            "next_run_at": next_run_at,
            "instruction": instruction,
            "description": description,
            "timezone": tz,
            "workspace_id": ws_id,
            "ticker": ticker,
        }
        if llm_model is not None:
            cleaned_model = llm_model.strip()
            spec["llm_model"] = (
                None if cleaned_model.lower() in ("", "default", "clear") else cleaned_model
            )
        if reasoning_effort is not None:
            cleaned_effort = reasoning_effort.strip().lower()
            spec["reasoning_effort"] = (
                None if cleaned_effort in ("", "default", "clear", "null") else cleaned_effort
            )
        result = await schedule_dalton_automation_helper(
            name,
            spec,
            user_id=user_id,
            workspace_id=ws_id,
            caller_workspace_id=caller_ws_id,
            ticker=ticker,
            role=role,
            action=action,
        )
        return json.dumps(result, ensure_ascii=False, default=str)

    @tool("dalton_coverage_tracking")
    async def dalton_coverage_tracking(
        action: str,
        ticker: str | None = None,
        workspace_id: str | None = None,
        source: str = "user",
        override_pause_versions: dict[str, int] | None = None,
        config: RunnableConfig = None,
    ) -> str:
        """Inspect, enable, or disable the standard autonomous tracking suite (`watch`, `delta`, `move-up`, `move-down`) for a company workspace — or the two sector tasks (`agenda`, `delta`) for a sector workspace.
        Analysts are restricted to their current workspace (company or sector) and refused on any other subject; Chief of Staff can target any company workspace via `ticker` or `workspace_id`, and any sector workspace via `workspace_id` (a sector has no ticker).

        Args:
            action: `"status"` to inspect tracking state and next run times, `"enable"` to create or resume the standard tracking suite, or `"disable"` to pause all of the subject's tasks (including `-earn-*` for companies, and tasks left on an older workspace for sectors) without deleting them.
            ticker: Company ticker symbol (e.g. `"NVDA"`). Used by Chief of Staff when `workspace_id` is omitted; rejected for analysts if it does not match their current workspace, and refused on a sector workspace (sectors carry no ticker).
            workspace_id: Target workspace UUID (company or sector). Defaults to the active workspace for analysts.
            source: `"user"` (default, explicit user/conversation enable with `force=True`) or `"coverage_finish"` (post-coverage auto-enable that respects `paused_by_user`).

        Returns:
            JSON object with derived status (`enabled`, `disabled`, or `incomplete`), `paused_by_user` flag, and each task's schedule and `next_run_at` (sector statuses additionally carry `subject_kind`, `unit_id`, and the resolved due timezone).
        """
        configurable = (config or {}).get("configurable") or {}
        user_id = str(configurable.get("user_id") or "").strip()
        if not user_id:
            raise ValueError("user_id is required")

        act = str(action or "").strip().lower()
        if act not in {"status", "enable", "disable"}:
            return json.dumps(
                {
                    "ok": False,
                    "error": "invalid_action",
                    "message": f"不支持的 action `{action}`，仅支持 `status`、`enable`、`disable`。",
                },
                ensure_ascii=False,
            )

        src = str(source or "user").strip().lower()
        if src not in {"user", "coverage_finish"}:
            return json.dumps(
                {
                    "ok": False,
                    "error": "invalid_source",
                    "message": f"不支持的 source `{source}`，仅支持 `user` 或 `coverage_finish`。",
                },
                ensure_ascii=False,
            )

        current_ws = str(configurable.get("workspace_id") or "").strip()
        passed_ws = str(workspace_id or "").strip()
        passed_ticker = str(ticker or "").strip().upper()

        if role != "chief_of_staff":
            if not current_ws or current_ws.lower() == "home":
                return json.dumps(
                    {
                        "ok": False,
                        "error": "forbidden_workspace",
                        "message": "公司分析师必须在当前公司工作区内调用此工具。",
                    },
                    ensure_ascii=False,
                )
            if passed_ws and passed_ws != current_ws:
                return json.dumps(
                    {
                        "ok": False,
                        "error": "forbidden_workspace",
                        "message": "公司分析师只能操作自己所在的工作区，禁止操作其他公司工作区。",
                    },
                    ensure_ascii=False,
                )
            # 行业工作区（codex r2 #5）：统一身份先于公司 ticker 解析——行业
            # 分析师直接走行业实现（tracking 内部按 subject_kind 分派），
            # 不再因解析不出公司 ticker 被一刀切拒绝。行业没有 ticker，
            # 显式传 ticker 一律拒绝，不给"猜一个"留口。
            # 开关门控（codex r3 #6）：开关关闭时连身份查询都不发，
            # 公司路径与 P3 前逐字一致（零新增查询）。
            # 先查 Web 读权限再解析当前工作区身份（codex r7 中 2 / r8 中 1）：所有
            # 操作都先验证当前工作区可读，避免 CoS 可读但 Web 隐藏的工作区把 UUID 写进拒信。
            if is_coverage_units_enabled():
                from src.dalton.sharing import require_workspace_access

                try:
                    await require_workspace_access(
                        current_ws, user_id, channel="web", need="read"
                    )
                except HTTPException:
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "forbidden_workspace",
                            "message": "当前工作区不存在或无权限访问。",
                        },
                        ensure_ascii=False,
                    )
            sector_current = None
            if is_coverage_units_enabled():
                from src.dalton.autonomy.tracking import _resolve_workspace_sector
                from src.dalton.coverage.identity import CoverageIdentityUnavailableError

                try:
                    sector_current = await _resolve_workspace_sector(current_ws)
                except CoverageIdentityUnavailableError as exc:
                    logger.warning(
                        "[DALTON_DIRECTOR_TOOLS] tracking sector check unavailable for %s: %s",
                        current_ws,
                        exc,
                    )
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "coverage_identity_unavailable",
                            "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
                        },
                        ensure_ascii=False,
                    )
            if sector_current is not None:
                if passed_ticker:
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "forbidden_workspace",
                            "message": (
                                f"当前工作区（{current_ws}）是行业覆盖单元，没有公司 ticker；"
                                "行业跟踪不接受 ticker 参数，省略后重试即可。"
                            ),
                        },
                        ensure_ascii=False,
                    )
                target_ws_id = current_ws
            else:
                try:
                    cur_ticker = str(await _resolve_workspace_ticker(current_ws) or "").strip().upper()
                except Exception as exc:
                    from src.dalton.coverage.identity import CoverageIdentityUnavailableError

                    if isinstance(exc, CoverageIdentityUnavailableError):
                        logger.warning(
                            "[DALTON_DIRECTOR_TOOLS] tracking ticker resolution unavailable for %s: %s",
                            current_ws,
                            exc,
                        )
                        return json.dumps(
                            {
                                "ok": False,
                                "error": "coverage_identity_unavailable",
                                "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
                            },
                            ensure_ascii=False,
                        )
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "forbidden_workspace",
                            "message": f"无法解析当前工作区（{current_ws}）对应的公司 ticker，拒绝操作：{exc}",
                        },
                        ensure_ascii=False,
                    )
                if not cur_ticker:
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "forbidden_workspace",
                            "message": f"无法解析当前工作区（{current_ws}）对应的公司 ticker，拒绝操作。",
                        },
                        ensure_ascii=False,
                    )
                if passed_ticker:
                    if passed_ticker != cur_ticker:
                        return json.dumps(
                            {
                                "ok": False,
                                "error": "forbidden_workspace",
                                "message": f"公司分析师只能操作当前工作区（{cur_ticker}），禁止操作 {passed_ticker}。",
                            },
                            ensure_ascii=False,
                        )
                    resolved_by_ticker = await resolve_workspace_id_by_ticker(passed_ticker, user_id)
                    if resolved_by_ticker is not None and str(resolved_by_ticker).strip() != current_ws:
                        return json.dumps(
                            {
                                "ok": False,
                                "error": "forbidden_workspace",
                                "message": f"公司分析师只能操作当前工作区，禁止操作其他公司（{passed_ticker}）。",
                            },
                            ensure_ascii=False,
                        )
                target_ws_id = current_ws
        else:
            if passed_ws:
                target_ws_id = passed_ws
            elif passed_ticker:
                resolved_ws = await resolve_workspace_id_by_ticker(passed_ticker, user_id)
                if not resolved_ws:
                    # Round-2 F: 按 ticker 跨所有者再解析一次——工作区存在但不
                    # 属于调用者时，给出 owner-only 的原因，而不是"未找到"。
                    resolved_ws = await resolve_workspace_id_by_ticker_any_owner(
                        passed_ticker, user_id
                    )
                if not resolved_ws:
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "workspace_not_found",
                            "message": f"未找到 {passed_ticker} 对应的公司工作区。",
                        },
                        ensure_ascii=False,
                    )
                target_ws_id = resolved_ws
            elif current_ws and current_ws.lower() != "home":
                target_ws_id = current_ws
            else:
                return json.dumps(
                    {
                        "ok": False,
                        "error": "missing_target",
                        "message": "Chief of Staff 必须通过 `ticker` 或 `workspace_id` 指定目标公司工作区。",
                    },
                    ensure_ascii=False,
                )

        if act == "status":
            # Round-2 F: 有读权限的同事可查状态；跟踪任务挂在所有者名下，
            # 按所有者的自动化记录报告，避免把已开启的跟踪误报成 disabled。
            from contextlib import nullcontext
            from src.dalton.coverage.identity import CoverageIdentityUnavailableError
            from src.dalton.sharing import require_workspace_access

            status_ws_row = await verify_workspace_access(
                target_ws_id, user_id, need="read", channel="cos"
            )
            from src.dalton.autonomy.tracking import resolve_workspace_tracking_owner

            units_enabled = is_coverage_units_enabled()
            if units_enabled:
                await require_workspace_access(
                    target_ws_id, user_id, channel="web", need="read"
                )
            status_owner = (
                await resolve_workspace_tracking_owner(target_ws_id, status_ws_row)
                or str((status_ws_row or {}).get("user_id") or "").strip()
                or user_id
            )
            viewer_ctx = system_job_viewer_context(user_id) if units_enabled else nullcontext()
            try:
                with viewer_ctx:
                    res = await get_tracking_status(status_owner, target_ws_id)
            except CoverageIdentityUnavailableError as exc:
                logger.warning(
                    "[DALTON_DIRECTOR_TOOLS] get_tracking_status unavailable for %s: %s",
                    target_ws_id,
                    exc,
                )
                return json.dumps(
                    {
                        "ok": False,
                        "error": "coverage_identity_unavailable",
                        "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
                    },
                    ensure_ascii=False,
                )
        else:
            # 开启/停用只允许所有者（所有入口统一），并把调度层
            # （schedule_dalton_automation_helper）的通用 403 换成说明原因的
            # 文案，不改权限本身。
            from src.dalton.coverage.identity import CoverageIdentityUnavailableError

            task_owner = await _verify_tracking_workspace_owner(target_ws_id, user_id)
            try:
                if act == "enable":
                    # r4 Decision 3: tool-triggered enable respects manual pauses unless version-authorized
                    allow_override = src == "user" and override_pause_versions is not None
                    res = await enable_tracking(
                        task_owner,
                        target_ws_id,
                        force=allow_override,
                        respect_user_pause=not allow_override,
                        override_pause_versions=override_pause_versions if allow_override else None,
                        viewer_user_id=user_id,
                    )
                else:
                    res = await disable_tracking(
                        task_owner,
                        target_ws_id,
                        viewer_user_id=user_id,
                    )
            except CoverageIdentityUnavailableError as exc:
                logger.warning(
                    "[DALTON_DIRECTOR_TOOLS] tracking toggle unavailable for %s: %s",
                    target_ws_id,
                    exc,
                )
                return json.dumps(
                    {
                        "ok": False,
                        "error": "coverage_identity_unavailable",
                        "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
                    },
                    ensure_ascii=False,
                )
            except HTTPException as exc:
                if exc.status_code == 403:
                    raise HTTPException(
                        status_code=403,
                        detail=TRACKING_OWNER_ONLY_DETAIL,
                    ) from exc
                raise
        return json.dumps(res, ensure_ascii=False, default=str)

    async def _dalton_system_jobs_impl(
        action: str = "list",
        key: str | None = None,
        cron_expr: str | None = None,
        timezone: str | None = None,
        notify_routes: list[str] | None = None,
        scope: str | None = None,
        cap_usd: float | None = None,
        config: RunnableConfig = None,
    ) -> str:
        from src.dalton.autonomy.system_jobs import (
            classify_system_job_key,
            get_system_job_status,
            list_system_jobs,
            rollback_data_task_config,
            run_system_job_now,
            toggle_system_job,
        )
        from src.dalton.autonomy.tracking import (
            _resolve_workspace_ticker,
            resolve_workspace_id_by_ticker,
        )

        act = str(action or "").strip().lower()
        if act not in (
            "list",
            "status",
            "enable",
            "disable",
            "update",
            "rollback",
            "run_now",
            "get_cash_fallback_cap",
            "set_cash_fallback_cap",
        ):
            return json.dumps(
                {
                    "ok": False,
                    "error": "invalid_action",
                    "message": "action 必须为 list、status、enable、disable、update、rollback、run_now、get_cash_fallback_cap 或 set_cash_fallback_cap",
                },
                ensure_ascii=False,
            )

        configurable = (config or {}).get("configurable") or {}
        user_id = str(configurable.get("user_id") or "").strip()
        if not user_id:
            raise ValueError("user_id is required")

        if act in ("get_cash_fallback_cap", "set_cash_fallback_cap"):
            if role != "chief_of_staff":
                return json.dumps(
                    {
                        "ok": False,
                        "error": "forbidden",
                        "message": "仅研究总监可读写无人值守现金保底每日上限。",
                    },
                    ensure_ascii=False,
                )
            from src.dalton.access_tiers import is_admin_user
            from src.dalton.budget.service import (
                get_budget_settings,
                update_unattended_cash_daily_cap,
            )
            from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
            from src.dalton.settings import is_dalton_auth_enabled

            caller_is_admin = (
                await is_admin_user(user_id) if is_dalton_auth_enabled() else True
            )
            if act == "get_cash_fallback_cap":
                settings_out = await get_budget_settings(
                    user_id, include_company=caller_is_admin
                )
                payload: dict[str, Any] = {
                    "ok": True,
                    "unattended_cash_daily_cap_usd": settings_out.get(
                        "unattended_cash_daily_cap_usd"
                    ),
                }
                if caller_is_admin:
                    payload["company_unattended_cash_daily_cap_usd"] = settings_out.get(
                        "company_unattended_cash_daily_cap_usd"
                    )
                return json.dumps(payload, ensure_ascii=False, default=str)

            target_scope = str(scope or "personal").strip().lower() or "personal"
            if target_scope not in ("personal", "company"):
                return json.dumps(
                    {
                        "ok": False,
                        "error": "invalid_scope",
                        "message": "scope 必须为 personal 或 company。",
                    },
                    ensure_ascii=False,
                )
            if target_scope == "company" and not caller_is_admin:
                return json.dumps(
                    {
                        "ok": False,
                        "error": "forbidden",
                        "message": "仅管理员可修改公司主体现金保底每日上限。",
                    },
                    ensure_ascii=False,
                )
            if cap_usd is None:
                return json.dumps(
                    {
                        "ok": False,
                        "error": "invalid_cap",
                        "message": "请提供非负美元金额 cap_usd（设为 0 表示停用保底）。",
                    },
                    ensure_ascii=False,
                )
            subject_id = (
                COMPANY_SYSTEM_USER_ID if target_scope == "company" else user_id
            )
            try:
                updated = await update_unattended_cash_daily_cap(subject_id, cap_usd)
            except ValueError as exc:
                return json.dumps(
                    {
                        "ok": False,
                        "error": "invalid_cap",
                        "message": str(exc),
                    },
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "ok": True,
                    "scope": target_scope,
                    "subject_id": subject_id,
                    "unattended_cash_daily_cap_usd": updated.get(
                        "unattended_cash_daily_cap_usd"
                    ),
                },
                ensure_ascii=False,
                default=str,
            )
        current_ws = str(configurable.get("workspace_id") or "").strip() or None
        raw_key = str(key or "").strip() or None

        if role != "chief_of_staff":
            if not current_ws or current_ws.lower() == "home":
                return json.dumps(
                    {
                        "ok": False,
                        "error": "missing_workspace",
                        "message": "公司分析师必须在当前公司工作区内调用此工具。",
                    },
                    ensure_ascii=False,
                )
            # 行业工作区（codex r2 #5）：analyst 可以管理自己所在行业工作区的
            # sector 任务，权限规则与公司 scope 一致——只准当前工作区（key
            # 只认本单元的 slug / unit_id，服务层的解析走同一注册表）。
            # 开关门控（codex r3 #6）：关闭时零新增查询，公司路径原样。
            # 先查 Web 读权限再解析当前工作区身份（codex r7 中 2 / r8 中 1）：所有
            # 操作都先验证当前工作区可读，避免 CoS 可读但 Web 隐藏的行业工作区把 slug 写进拒信。
            if is_coverage_units_enabled():
                from src.dalton.sharing import require_workspace_access

                try:
                    await require_workspace_access(
                        current_ws, user_id, channel="web", need="read"
                    )
                except HTTPException:
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "forbidden_workspace",
                            "message": "当前工作区不存在或无权限访问。",
                        },
                        ensure_ascii=False,
                    )
            sector_current = None
            if is_coverage_units_enabled():
                from src.dalton.autonomy.tracking import _resolve_workspace_sector
                from src.dalton.coverage.identity import CoverageIdentityUnavailableError

                try:
                    sector_current = await _resolve_workspace_sector(current_ws)
                except CoverageIdentityUnavailableError as exc:
                    logger.warning(
                        "[DALTON_DIRECTOR_TOOLS] tracking sector check unavailable for %s: %s",
                        current_ws,
                        exc,
                    )
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "coverage_identity_unavailable",
                            "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
                        },
                        ensure_ascii=False,
                    )
            if sector_current is not None:
                sector_slug = str(sector_current["unit"].get("slug") or "").strip()
                sector_unit_id = str(sector_current["unit"].get("unit_id") or "").strip()
                if raw_key:
                    try:
                        key_scope, key_target = classify_system_job_key(raw_key)
                    except ValueError as exc:
                        return json.dumps(
                            {"ok": False, "error": "invalid_key", "message": str(exc)},
                            ensure_ascii=False,
                        )
                    if key_scope != "sector":
                        return json.dumps(
                            {
                                "ok": False,
                                "error": "forbidden_scope",
                                "message": f"行业分析师只能管理本行业任务（sector:{sector_slug}），禁止操作 {key_scope} 级任务（{raw_key}）。",
                            },
                            ensure_ascii=False,
                        )
                    if key_target.lower() not in {sector_slug.lower(), sector_unit_id.lower()}:
                        return json.dumps(
                            {
                                "ok": False,
                                "error": "forbidden_workspace",
                                "message": f"行业分析师只能操作当前行业工作区（sector:{sector_slug}），禁止操作 {raw_key}。",
                            },
                            ensure_ascii=False,
                        )
                sector_key = f"sector:{sector_slug}"
                if act in ("list", "status"):
                    # Round-3 decision 3: readable colleagues may look; the
                    # jobs live under the workspace owner's automations.
                    from src.dalton.autonomy.tracking import resolve_workspace_tracking_owner
                    from src.dalton.coverage.identity import CoverageIdentityUnavailableError

                    status_ws_row = await verify_workspace_access(
                        current_ws, user_id, need="read", channel="cos"
                    )
                    status_owner = (
                        await resolve_workspace_tracking_owner(
                            current_ws,
                            status_ws_row,
                            unit=sector_current.get("unit"),
                        )
                        or str((status_ws_row or {}).get("user_id") or "").strip()
                        or user_id
                    )
                    try:
                        with system_job_viewer_context(user_id):
                            res = await get_system_job_status(status_owner, sector_key)
                    except CoverageIdentityUnavailableError as exc:
                        logger.warning(
                            "[DALTON_DIRECTOR_TOOLS] analyst sector system-job status unavailable for %s: %s",
                            sector_key,
                            exc,
                        )
                        return json.dumps(
                            {
                                "ok": False,
                                "error": "coverage_identity_unavailable",
                                "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
                            },
                            ensure_ascii=False,
                        )
                    return json.dumps(res, ensure_ascii=False, default=str)
                if act in ("update", "rollback") or cron_expr is not None or timezone is not None or notify_routes is not None:
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "unsupported_scope",
                            "message": "仅公司公共数据任务（data:*）支持修改时间表（cron_expr/timezone）、推送目标（notify_routes）或按版本回退（rollback）。",
                        },
                        ensure_ascii=False,
                    )
                task_owner = await _verify_tracking_workspace_owner(current_ws, user_id)
                if act in ("enable", "disable"):
                    return await dalton_coverage_tracking.ainvoke(
                        {"action": act, "workspace_id": current_ws},
                        config=config,
                    )
                try:
                    with system_job_viewer_context(user_id):
                        res = await run_system_job_now(task_owner, sector_key)
                    return json.dumps(res, ensure_ascii=False, default=str)
                except Exception as exc:
                    from src.dalton.coverage.identity import CoverageIdentityUnavailableError

                    if isinstance(exc, CoverageIdentityUnavailableError):
                        logger.warning(
                            "[DALTON_DIRECTOR_TOOLS] analyst sector run_now unavailable for %s: %s",
                            sector_key,
                            exc,
                        )
                        return json.dumps(
                            {
                                "ok": False,
                                "error": "coverage_identity_unavailable",
                                "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
                            },
                            ensure_ascii=False,
                        )
                    return json.dumps(
                        {"ok": False, "error": "system_job_error", "message": str(exc)},
                        ensure_ascii=False,
                    )
            if raw_key:
                try:
                    scope, target = classify_system_job_key(raw_key)
                except ValueError as exc:
                    return json.dumps(
                        {"ok": False, "error": "invalid_key", "message": str(exc)},
                        ensure_ascii=False,
                    )
                if scope == "sector":
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "forbidden_workspace",
                            "message": "行业任务只能在对应的行业工作区内管理；当前工作区不是行业工作区。",
                        },
                        ensure_ascii=False,
                    )
                if scope != "company":
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "forbidden_scope",
                            "message": f"公司分析师只能管理本公司任务，禁止操作 {scope} 级任务（{raw_key}）。",
                        },
                        ensure_ascii=False,
                    )
                try:
                    cur_ticker = str(await _resolve_workspace_ticker(current_ws) or "").strip().upper()
                except Exception as exc:
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "forbidden_workspace",
                            "message": f"无法解析当前工作区（{current_ws}）对应的公司 ticker，拒绝操作：{exc}",
                        },
                        ensure_ascii=False,
                    )
                if not cur_ticker:
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "forbidden_workspace",
                            "message": f"无法解析当前工作区（{current_ws}）对应的公司 ticker，拒绝操作。",
                        },
                        ensure_ascii=False,
                    )
                norm_target = str(target or "").strip()
                if norm_target != current_ws:
                    if norm_target.upper() != cur_ticker:
                        return json.dumps(
                            {
                                "ok": False,
                                "error": "forbidden_workspace",
                                "message": f"公司分析师只能操作当前工作区（{cur_ticker}），禁止操作 {target}。",
                            },
                            ensure_ascii=False,
                        )
                    resolved_ws = await resolve_workspace_id_by_ticker(norm_target.upper(), user_id)
                    if resolved_ws is not None and str(resolved_ws).strip() != current_ws:
                        return json.dumps(
                            {
                                "ok": False,
                                "error": "forbidden_workspace",
                                "message": f"公司分析师只能管理当前工作区，禁止操作其他公司（{target}）。",
                            },
                            ensure_ascii=False,
                        )

            if act in ("list", "status"):
                # Round-3 decision 3: readable colleagues may look; report from
                # the workspace owner's automation rows.
                from contextlib import nullcontext
                from src.dalton.sharing import require_workspace_access

                from src.dalton.autonomy.tracking import resolve_workspace_tracking_owner

                status_ws_row = await verify_workspace_access(
                    current_ws, user_id, need="read", channel="cos"
                )
                units_enabled = is_coverage_units_enabled()
                if units_enabled:
                    await require_workspace_access(
                        current_ws, user_id, channel="web", need="read"
                    )
                status_owner = (
                    await resolve_workspace_tracking_owner(current_ws, status_ws_row)
                    or str((status_ws_row or {}).get("user_id") or "").strip()
                    or user_id
                )
                viewer_ctx = system_job_viewer_context(user_id) if units_enabled else nullcontext()
                try:
                    with viewer_ctx:
                        res = await get_system_job_status(status_owner, current_ws)
                except Exception as exc:
                    from src.dalton.coverage.identity import CoverageIdentityUnavailableError

                    if isinstance(exc, CoverageIdentityUnavailableError):
                        logger.warning(
                            "[DALTON_DIRECTOR_TOOLS] analyst company system-job status unavailable for %s: %s",
                            current_ws,
                            exc,
                        )
                        return json.dumps(
                            {
                                "ok": False,
                                "error": "coverage_identity_unavailable",
                                "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
                            },
                            ensure_ascii=False,
                        )
                    raise
                return json.dumps(res, ensure_ascii=False, default=str)
            if act in ("update", "rollback") or cron_expr is not None or timezone is not None or notify_routes is not None:
                return json.dumps(
                    {
                        "ok": False,
                        "error": "unsupported_scope",
                        "message": "仅公司公共数据任务（data:*）支持修改时间表（cron_expr/timezone）、推送目标（notify_routes）或按版本回退（rollback）。",
                    },
                    ensure_ascii=False,
                )
            task_owner = await _verify_tracking_workspace_owner(current_ws, user_id)
            if act in ("enable", "disable"):
                return await dalton_coverage_tracking.ainvoke(
                    {"action": act, "workspace_id": current_ws},
                    config=config,
                )
            try:
                with system_job_viewer_context(user_id):
                    res = await run_system_job_now(task_owner, current_ws)
                return json.dumps(res, ensure_ascii=False, default=str)
            except Exception as exc:
                from src.dalton.coverage.identity import CoverageIdentityUnavailableError

                if isinstance(exc, CoverageIdentityUnavailableError):
                    logger.warning(
                        "[DALTON_DIRECTOR_TOOLS] analyst company run_now unavailable for %s: %s",
                        current_ws,
                        exc,
                    )
                    return json.dumps(
                        {
                            "ok": False,
                            "error": "coverage_identity_unavailable",
                            "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
                        },
                        ensure_ascii=False,
                    )
                return json.dumps(
                    {"ok": False, "error": "system_job_error", "message": str(exc)},
                    ensure_ascii=False,
                )

        # Chief of Staff
        if act == "list" or (act == "status" and not raw_key):
            res = await list_system_jobs(user_id)
            return json.dumps(res, ensure_ascii=False, default=str)

        if not raw_key:
            return json.dumps(
                {
                    "ok": False,
                    "error": "missing_key",
                    "message": f"执行 {act} 时必须提供任务 key（如 dalton-data-health、company:NVDA）。",
                },
                ensure_ascii=False,
            )

        try:
            scope, target = classify_system_job_key(raw_key)
        except ValueError as exc:
            return json.dumps(
                {"ok": False, "error": "invalid_key", "message": str(exc)},
                ensure_ascii=False,
            )

        if scope == "ops" and act in ("enable", "disable", "run_now"):
            return json.dumps(
                {
                    "ok": False,
                    "error": "ops_readonly",
                    "message": "运维任务（ops）为只读展示，禁止在系统内开关或立即运行。",
                },
                ensure_ascii=False,
            )

        # Round-2 F: key=company:<TICKER> 的开关也只允许所有者。按 ticker 跨
        # 所有者解析得到他人工作区时，直接给 owner-only 文案，而不是让
        # toggle 走到"未找到公司自动跟踪任务"；uuid 形态的 target 由下面
        # toggle 内部的所有者检查兜住。
        if (
            scope == "company"
            and act in ("enable", "disable")
            and not (len(target) >= 32 and "-" in target)
        ):
            owned_ws = await resolve_workspace_id_by_ticker(target, user_id)
            if (
                not owned_ws
                and await resolve_workspace_id_by_ticker_any_owner(target, user_id)
            ):
                return json.dumps(
                    {
                        "ok": False,
                        "error": "tracking_owner_only",
                        "message": TRACKING_OWNER_ONLY_DETAIL,
                    },
                    ensure_ascii=False,
                )

        # Round-3/4/5: company/sector status is reported from the workspace
        # owner's automation rows, for any caller who can read the workspace.
        # The resolver runs the real read gate; company keys are passed on as
        # the VERIFIED workspace UUID so the status lookup never re-resolves
        # the raw ticker under the caller. An unreadable (or missing) key gets
        # EXACTLY the "not found" answer a nonexistent key produces — falling
        # back to get_system_job_status(caller, raw_key) would let the layer
        # below accept the raw UUID and resolve the ticker (a leak), so the
        # not-found shape is built here and permission errors collapse into it.
        if act == "status" and scope in ("company", "sector"):
            from src.dalton.coverage.identity import CoverageIdentityUnavailableError

            try:
                owner_ws = await _resolve_system_job_owner_ws(scope, target, user_id)
            except CoverageIdentityUnavailableError as exc:
                logger.warning(
                    "[DALTON_DIRECTOR_TOOLS] system-jobs status resolver unavailable for %s: %s",
                    raw_key,
                    exc,
                )
                return json.dumps(
                    {
                        "ok": False,
                        "error": "coverage_identity_unavailable",
                        "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
                    },
                    ensure_ascii=False,
                )
            except HTTPException:
                owner_ws = None
            if owner_ws is None:
                missing_word = "行业" if scope == "sector" else "公司"
                return json.dumps(
                    {
                        "ok": False,
                        "error": "system_job_error",
                        "message": f"未找到{missing_word}自动跟踪任务: {raw_key}",
                    },
                    ensure_ascii=False,
                )
            owner_ws_id, owner_id = owner_ws
            job_key = f"company:{owner_ws_id}" if scope == "company" else raw_key
            try:
                with system_job_viewer_context(user_id):
                    res = await get_system_job_status(owner_id, job_key)
            except CoverageIdentityUnavailableError as exc:
                logger.warning(
                    "[DALTON_DIRECTOR_TOOLS] system-jobs status unavailable for %s: %s",
                    job_key,
                    exc,
                )
                return json.dumps(
                    {
                        "ok": False,
                        "error": "coverage_identity_unavailable",
                        "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
                    },
                    ensure_ascii=False,
                )
            return json.dumps(res, ensure_ascii=False, default=str)

        try:
            if scope != "data" and (
                act in ("update", "rollback")
                or cron_expr is not None
                or timezone is not None
                or notify_routes is not None
            ):
                return json.dumps(
                    {
                        "ok": False,
                        "error": "unsupported_scope",
                        "message": "仅公司公共数据任务（data:*）支持修改时间表（cron_expr/timezone）、推送目标（notify_routes）或按版本回退（rollback）。",
                    },
                    ensure_ascii=False,
                )

            if act == "status":
                res = await get_system_job_status(user_id, raw_key)
            elif act == "rollback":
                res = await rollback_data_task_config(
                    actor_user_id=user_id,
                    job_key=raw_key,
                )
            elif act == "update":
                res = await toggle_system_job(
                    user_id,
                    raw_key,
                    enabled=None,
                    notify_routes=notify_routes,
                    cron_expr=cron_expr,
                    timezone=timezone,
                    actor_user_id=user_id,
                )
            elif act in ("enable", "disable"):
                if scope == "data":
                    res = await toggle_system_job(
                        user_id,
                        raw_key,
                        enabled=(act == "enable"),
                        notify_routes=notify_routes,
                        cron_expr=cron_expr,
                        timezone=timezone,
                        actor_user_id=user_id,
                    )
                else:
                    task_owner = user_id
                    if scope in ("company", "sector"):
                        owner_ws = await _resolve_system_job_owner_ws(scope, target, user_id)
                        if owner_ws is not None:
                            task_owner = await _verify_tracking_workspace_owner(
                                owner_ws[0], user_id
                            )
                    with system_job_viewer_context(user_id):
                        res = await toggle_system_job(
                            task_owner,
                            raw_key,
                            act == "enable",
                        )
            else:
                if scope == "data":
                    res = await run_system_job_now(
                        user_id,
                        raw_key,
                        actor_user_id=user_id,
                    )
                else:
                    task_owner = user_id
                    if scope in ("company", "sector"):
                        owner_ws = await _resolve_system_job_owner_ws(scope, target, user_id)
                        if owner_ws is not None:
                            task_owner = await _verify_tracking_workspace_owner(
                                owner_ws[0], user_id
                            )
                    with system_job_viewer_context(user_id):
                        res = await run_system_job_now(task_owner, raw_key)
            return json.dumps(res, ensure_ascii=False, default=str)
        except HTTPException as exc:
            # Round-2 F: toggle/run_now 深处的调度层所有者 403 统一换成
            # owner-only 文案。
            if exc.status_code == 403:
                return json.dumps(
                    {
                        "ok": False,
                        "error": "tracking_owner_only",
                        "message": TRACKING_OWNER_ONLY_DETAIL,
                    },
                    ensure_ascii=False,
                )
            raise
        except PermissionError as exc:
            err_code = (
                "ops_readonly"
                if scope == "ops"
                else ("forbidden_internal" if scope == "data" else "forbidden_pm")
            )
            return json.dumps(
                {"ok": False, "error": err_code, "message": str(exc)},
                ensure_ascii=False,
            )
        except Exception as exc:
            from src.dalton.coverage.identity import CoverageIdentityUnavailableError

            if isinstance(exc, CoverageIdentityUnavailableError):
                logger.warning(
                    "[DALTON_DIRECTOR_TOOLS] system-jobs command unavailable for %s: %s",
                    raw_key,
                    exc,
                )
                return json.dumps(
                    {
                        "ok": False,
                        "error": "coverage_identity_unavailable",
                        "message": "工作区覆盖身份暂时无法解析（覆盖登记表查询失败），请稍后重试。",
                    },
                    ensure_ascii=False,
                )
            return json.dumps(
                {"ok": False, "error": "system_job_error", "message": str(exc)},
                ensure_ascii=False,
            )

    _dalton_system_jobs_impl.__doc__ = _build_system_jobs_description(
        data_jobs_enabled=has_capability(CapabilityId.DATA_JOBS),
        ops_jobs_enabled=is_ops_jobs_enabled(),
        channel_gateway_enabled=has_capability(CapabilityId.CHANNEL_GATEWAY),
        role=role,
    )
    dalton_system_jobs = tool("dalton_system_jobs")(_dalton_system_jobs_impl)

    if role == "chief_of_staff":
        # 跨层请求台账与覆盖单元登记工具只在覆盖单元开关开启时挂载：
        # 开关关闭时 CoS 的工具面与 upstream 完全一致，公司路径不多一个入口
        # （request_lock 锁的是默认开关下的工具清单，这里的门控让锁不动）。
        cos_tools = [
            dalton_coverage_board,
            dalton_record_plan,
            dalton_agenda_note,
            dalton_watch_event,
            dalton_resolve_signals,
            dalton_publish_earnings_calendar,
            dalton_schedule_automation,
            dalton_coverage_tracking,
            dalton_system_jobs,
        ]
        if is_coverage_units_enabled():
            cos_tools.insert(2, dalton_cross_unit_request)
            cos_tools.insert(3, dalton_coverage_unit)
        return cos_tools
    return [dalton_schedule_automation, dalton_coverage_tracking, dalton_system_jobs]
