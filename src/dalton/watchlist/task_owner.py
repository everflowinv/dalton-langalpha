"""Company-task personal watchlist owner resolution, admin rebind notice, and isolated input writer.

Batch 4 (Decision 11 & 12):
- Company-scoped cross-ticker tasks (e.g. ``richard-2.json`` / ``richard-coverage-weekly`` and
  ``richard.json`` / ``richard-earnings``) bind their watchlist owner via
  ``automations.metadata.watchlist_owner_user_id``.
- Before execution, the owner's three-tier personal watchlist (Core / Watch / Radar) is rendered
  into a per-run isolated input file ``state/watchlist_input/<run_id>.yaml`` in the task workspace
  and passed to the skill via ``wake_note`` (``--coverage-file``).
  Shared company ``Home`` never receives any member's personal watchlist.
- If the task is unbound (``owner_unbound``) or the bound owner has been removed / suspended /
  demoted to ``external`` (``owner_inactive``), the run skips the personal watchlist portion and
  emits one admin rebind notice.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import yaml

from src.dalton.access_tiers import (
    check_team_member_status_live,
    get_user_tier,
    list_admin_user_ids,
)
from src.dalton.capabilities import CapabilityId, has_capability
from src.dalton.company_identity import (
    COMPANY_SYSTEM_USER_ID,
    is_company_system_user,
)
from src.dalton.coverage.models import row_to_company
from src.dalton.database import coverage as coverage_db

logger = logging.getLogger(__name__)

WATCHLIST_OWNER_METADATA_KEY = "watchlist_owner_user_id"
ISOLATED_WATCHLIST_INPUT_DIR = "state/watchlist_input"
ISOLATED_WATCHLIST_MAX_AGE_MINUTES = 24 * 60
WATCHLIST_OWNER_REBIND_NOTICE_SOURCE = "watchlist_owner_rebind_notice"
_RUN_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")

OWNER_WATCHLIST_REPORT_PROFILES: frozenset[str] = frozenset(
    {
        "richard-coverage-weekly",
        "richard-earnings",
    }
)
OWNER_WATCHLIST_SKILLS: frozenset[str] = frozenset(
    {
        "dalton-richard-coverage-weekly",
        "dalton-richard-earnings",
    }
)

OwnerStatus = Literal["ok", "owner_unbound", "owner_inactive"]


@dataclass(frozen=True)
class WatchlistOwnerResolution:
    """Result of resolving ``metadata.watchlist_owner_user_id`` for a company task."""

    owner_user_id: str | None
    status: OwnerStatus
    configured_owner_user_id: str | None = None
    reason: str | None = None

    @property
    def is_valid(self) -> bool:
        return self.status == "ok" and bool(self.owner_user_id)


@dataclass(frozen=True)
class TaskWatchlistPrepResult:
    """Outcome of preparing a company task's isolated personal watchlist input file."""

    applicable: bool
    status: Literal["not_applicable", "ok", "owner_unbound", "owner_inactive", "write_failed"]
    owner_user_id: str | None = None
    input_rel_path: str | None = None
    written: bool = False
    skipped_personal_watchlist: bool = False
    admin_notice: dict[str, Any] | None = None
    wake_note: str | None = None


def extract_watchlist_owner_user_id(metadata: Any) -> str | None:
    """Extract normalized ``metadata.watchlist_owner_user_id`` or ``None``."""
    if not isinstance(metadata, Mapping):
        return None
    raw = metadata.get(WATCHLIST_OWNER_METADATA_KEY)
    if raw is None:
        return None
    cleaned = str(raw).strip()
    return cleaned or None


def _extract_report_profile_name(metadata: Any) -> str:
    if not isinstance(metadata, Mapping):
        return ""
    rp = metadata.get("report_profile")
    if isinstance(rp, Mapping):
        return str(rp.get("profile") or "").strip().lower()
    if isinstance(rp, str):
        return rp.strip().lower()
    return ""


def isolated_watchlist_input_rel(execution_id: str | None = None) -> str:
    """Return a per-run isolated input path under ``state/watchlist_input/``."""
    raw = str(execution_id or "").strip()
    cleaned = _RUN_ID_SAFE_RE.sub("_", raw).strip("._-") if raw else ""
    run_key = cleaned[:80] if cleaned else f"run-{uuid.uuid4().hex[:16]}"
    return f"{ISOLATED_WATCHLIST_INPUT_DIR}/{run_key}.yaml"


def automation_uses_owner_watchlist(automation: Mapping[str, Any] | None) -> bool:
    """Return True only for Richard's two company tasks that read an owner's personal watchlist.

    Matches strictly by ``metadata.report_profile`` or skill name in ``instruction``
    (never by task display ``name``).
    """
    if not isinstance(automation, Mapping):
        return False
    scope = str(automation.get("scope") or "").strip().lower()
    user_id = str(automation.get("user_id") or "").strip()
    if scope != "company" and not is_company_system_user(user_id):
        return False
    meta = automation.get("metadata")
    if _extract_report_profile_name(meta) in OWNER_WATCHLIST_REPORT_PROFILES:
        return True
    instruction = str(automation.get("instruction") or "").lower()
    for skill in OWNER_WATCHLIST_SKILLS:
        if skill in instruction:
            return True
    return False


async def _check_user_standing(user_id: str) -> Literal["active", "suspended", "check_failed"]:
    """Fail-closed standing check: unknown accounts, ``suspended is None``, or errors return ``check_failed``."""
    try:
        from src.server.services.account import AccountUnknown, read_standing

        standing = await read_standing(user_id)
        # An unknown account (auth service unreachable) reads as not suspended;
        # only a known account answers the question.
        suspended = (
            getattr(standing, "suspended", None)
            if getattr(standing, "account", None) is not None
            else None
        )
        if suspended is None:
            logger.warning(
                "[DALTON_WATCHLIST] account standing suspended is None (unknown) for owner_user_id=%s",
                user_id,
            )
            return "check_failed"
        return "suspended" if bool(suspended) else "active"
    except AccountUnknown:
        logger.warning(
            "[DALTON_WATCHLIST] account standing unknown for owner_user_id=%s",
            user_id,
        )
        return "check_failed"
    except Exception as exc:
        logger.warning(
            "[DALTON_WATCHLIST] account standing lookup failed for owner_user_id=%s: %s",
            user_id,
            type(exc).__name__,
        )
        return "check_failed"


async def validate_watchlist_owner_candidate(
    user_id: str | None,
    *,
    conn: Any = None,
) -> WatchlistOwnerResolution:
    """Validate that ``user_id`` is an active ``admin`` or ``internal`` human member (fail-closed)."""
    uid = str(user_id or "").strip()
    if not uid:
        return WatchlistOwnerResolution(
            owner_user_id=None,
            status="owner_unbound",
            configured_owner_user_id=None,
            reason="missing_watchlist_owner_user_id",
        )
    if is_company_system_user(uid):
        return WatchlistOwnerResolution(
            owner_user_id=None,
            status="owner_inactive",
            configured_owner_user_id=uid,
            reason="company_system_user",
        )

    try:
        tier = await get_user_tier(uid, conn=conn) if conn is not None else await get_user_tier(uid)
    except Exception as exc:
        logger.warning(
            "[DALTON_WATCHLIST] get_user_tier failed for owner_user_id=%s: %s",
            uid,
            type(exc).__name__,
        )
        return WatchlistOwnerResolution(
            owner_user_id=None,
            status="owner_inactive",
            configured_owner_user_id=uid,
            reason="owner_check_failed",
        )
    if tier not in ("admin", "internal"):
        return WatchlistOwnerResolution(
            owner_user_id=None,
            status="owner_inactive",
            configured_owner_user_id=uid,
            reason=f"owner_tier_{tier}",
        )

    try:
        member_status = (
            await check_team_member_status_live(uid, conn=conn)
            if conn is not None
            else await check_team_member_status_live(uid)
        )
    except Exception as exc:
        logger.warning(
            "[DALTON_WATCHLIST] check_team_member_status_live failed for owner_user_id=%s: %s",
            uid,
            type(exc).__name__,
        )
        return WatchlistOwnerResolution(
            owner_user_id=None,
            status="owner_inactive",
            configured_owner_user_id=uid,
            reason="owner_check_failed",
        )
    if member_status == "removed":
        return WatchlistOwnerResolution(
            owner_user_id=None,
            status="owner_inactive",
            configured_owner_user_id=uid,
            reason="owner_removed",
        )
    if member_status != "active":
        logger.warning(
            "[DALTON_WATCHLIST] team member status inconclusive (%r) for owner_user_id=%s",
            member_status,
            uid,
        )
        return WatchlistOwnerResolution(
            owner_user_id=None,
            status="owner_inactive",
            configured_owner_user_id=uid,
            reason="owner_check_failed",
        )

    standing_status = await _check_user_standing(uid)
    if standing_status == "suspended":
        return WatchlistOwnerResolution(
            owner_user_id=None,
            status="owner_inactive",
            configured_owner_user_id=uid,
            reason="owner_suspended",
        )
    if standing_status != "active":
        return WatchlistOwnerResolution(
            owner_user_id=None,
            status="owner_inactive",
            configured_owner_user_id=uid,
            reason="owner_check_failed",
        )

    return WatchlistOwnerResolution(
        owner_user_id=uid,
        status="ok",
        configured_owner_user_id=uid,
        reason=None,
    )


async def resolve_company_task_watchlist_owner(
    automation: Mapping[str, Any],
    *,
    conn: Any = None,
) -> WatchlistOwnerResolution:
    """Resolve the active internal/admin watchlist owner from ``metadata.watchlist_owner_user_id``."""
    configured = extract_watchlist_owner_user_id(automation.get("metadata"))
    return await validate_watchlist_owner_candidate(configured, conn=conn)


def format_admin_rebind_notice(
    automation: Mapping[str, Any],
    resolution: WatchlistOwnerResolution,
) -> tuple[str, str]:
    """Build ``(title, text)`` prompting administrators according to the actual failure reason."""
    auto_id = str(automation.get("automation_id") or "").strip() or "unknown"
    auto_name = str(automation.get("name") or "").strip() or auto_id
    if resolution.status == "owner_unbound":
        title = "公司定时任务需要绑定观察名单负责人"
        cause = "尚未绑定个人观察名单负责人（metadata.watchlist_owner_user_id 为空）"
        action_line = (
            "处理方式：请管理员在「自动任务 → 公司任务」设置中绑定活跃的内部成员或管理员"
            "作为观察名单负责人，保存后下次运行自动恢复读取。"
        )
    elif resolution.reason == "owner_check_failed":
        who = resolution.configured_owner_user_id or "未知用户"
        title = "公司定时任务无法确认观察名单负责人状态"
        cause = f"无法确认负责人 {who} 的账户或成员状态（owner_check_failed）"
        action_line = "处理方式：无法确认负责人状态，请检查后再决定是否改绑。"
    else:
        who = resolution.configured_owner_user_id or "未知用户"
        title = "公司定时任务需要绑定观察名单负责人"
        cause = (
            f"原绑定负责人 {who} 当前不是可用的内部成员或管理员（可能已停用、移除、降级，或状态查询失败）"
            f"（{resolution.reason or 'owner_inactive'}）"
        )
        action_line = (
            "处理方式：请管理员在「自动任务 → 公司任务」设置中重新绑定活跃的内部成员或管理员"
            "作为观察名单负责人，保存后下次运行自动恢复读取。"
        )
    lines = [
        f"公司任务「{auto_name}」（{auto_id}）本次运行已跳过个人观察名单部分。",
        f"原因：{cause}。",
        action_line,
    ]
    return title, "\n".join(lines)


async def notify_admins_watchlist_owner_rebind(
    automation: Mapping[str, Any],
    resolution: WatchlistOwnerResolution,
    *,
    gateway_send_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    admin_ids_fn: Callable[[], Awaitable[Sequence[str]]] | None = None,
) -> dict[str, Any]:
    """Emit one admin rebind notice when a company task's watchlist owner is unbound or inactive."""
    title, text = format_admin_rebind_notice(automation, resolution)
    auto_id = str(automation.get("automation_id") or "").strip()
    logger.warning(
        "[DALTON_WATCHLIST] %s (automation_id=%s status=%s reason=%s)",
        text.replace("\n", " "),
        auto_id,
        resolution.status,
        resolution.reason,
    )

    result: dict[str, Any] = {
        "status": resolution.status,
        "reason": resolution.reason,
        "title": title,
        "message": text,
        "notified": False,
        "sent_targets": [],
        "admin_user_ids": [],
    }
    if not has_capability(CapabilityId.CHANNEL_GATEWAY) and gateway_send_fn is None:
        return result

    try:
        pm_ids = list(
            await (admin_ids_fn() if admin_ids_fn is not None else list_admin_user_ids())
        )
    except Exception as exc:
        logger.warning(
            "[DALTON_WATCHLIST] list_admin_user_ids failed during rebind notice: %s",
            type(exc).__name__,
        )
        return result

    result["admin_user_ids"] = [str(uid).strip() for uid in pm_ids if str(uid).strip()]
    if not result["admin_user_ids"]:
        return result

    try:
        from src.dalton.llm.model_prefs import resolve_dalton_notify_targets
        from src.dalton.notify.dispatch import send_dalton_gateway_notice
        from src.dalton.services.report_delivery import (
            _resolve_admin_target_map,
            list_caller_dm_identities,
        )

        per_admin_targets = await _resolve_admin_target_map(
            result["admin_user_ids"],
            resolve_targets_fn=resolve_dalton_notify_targets,
            list_dm_identities_fn=list_caller_dm_identities,
        )
        eff_send = gateway_send_fn or send_dalton_gateway_notice
        sent_targets: list[str] = []
        for admin_id, targets in per_admin_targets.items():
            for single_target in targets:
                try:
                    res = await eff_send(
                        source=WATCHLIST_OWNER_REBIND_NOTICE_SOURCE,
                        user_id=admin_id,
                        targets=[single_target],
                        title=title,
                        text=text,
                        automation_id=auto_id,
                        template="orange",
                    )
                    if isinstance(res, Mapping) and res.get("ok") is not False:
                        sent_targets.append(single_target)
                    else:
                        logger.warning(
                            "[DALTON_WATCHLIST] admin rebind notice returned failure for admin=%s target=%s res=%r",
                            admin_id,
                            single_target,
                            res,
                        )
                except Exception as send_exc:
                    logger.warning(
                        "[DALTON_WATCHLIST] admin rebind notice send failed for admin=%s: %s",
                        admin_id,
                        type(send_exc).__name__,
                    )
        result["sent_targets"] = sent_targets
        result["notified"] = bool(sent_targets)
    except Exception as exc:
        logger.warning(
            "[DALTON_WATCHLIST] admin rebind notice dispatch failed: %s",
            type(exc).__name__,
        )
    return result


async def _resolve_workspace_sandbox_backend(
    workspace_id: str,
    *,
    user_id: str,
    conn: Any = None,
) -> Any:
    """Resolve a ``SandboxBackend`` for the task's dedicated non-Home workspace."""
    from harness.agent.backends.sandbox import SandboxBackend
    from harness.core.paths import SandboxLayout
    from src.server.database.workspace import get_workspace
    from src.server.services.workspace_manager import WorkspaceManager

    workspace_manager = WorkspaceManager.get_instance()
    session = await workspace_manager.get_session_for_workspace(
        str(workspace_id), user_id=user_id
    )
    if not hasattr(session, "sandbox") or session.sandbox is None:
        raise RuntimeError(f"Sandbox session unavailable for workspace {workspace_id}")
    row = await get_workspace(str(workspace_id), conn=conn) or {}
    dir_name = row.get("dir_name")
    layout = SandboxLayout(session.sandbox.working_dir).for_workspace(dir_name)
    return SandboxBackend(session.sandbox, layout.workspace)


async def _prune_stale_isolated_watchlist_files(backend: Any) -> None:
    """Delete only stale files older than 24 hours under ``state/watchlist_input/``.

    Preserves recent per-run files belonging to concurrent runs.
    """
    if hasattr(backend, "aexecute"):
        res = await backend.aexecute(
            f"if [ -d {ISOLATED_WATCHLIST_INPUT_DIR} ]; then "
            f"find {ISOLATED_WATCHLIST_INPUT_DIR} -maxdepth 1 -type f "
            f"-mmin +{ISOLATED_WATCHLIST_MAX_AGE_MINUTES} -delete 2>/dev/null; fi; true"
        )
        exit_code = getattr(res, "exit_code", 0)
        if exit_code not in (0, None):
            raise RuntimeError(
                f"Failed to prune stale files in {ISOLATED_WATCHLIST_INPUT_DIR} (exit_code={exit_code})"
            )
        return
    if hasattr(backend, "prune_stale_files"):
        await backend.prune_stale_files(ISOLATED_WATCHLIST_INPUT_DIR, ISOLATED_WATCHLIST_MAX_AGE_MINUTES)
        return
    raise RuntimeError("Unsupported sandbox backend interface for stale file pruning")


async def _remove_isolated_watchlist_file(backend: Any, rel_path: str) -> None:
    """Remove only this run's own isolated file (used to clean up after a failed write)."""
    if not rel_path or not rel_path.startswith(f"{ISOLATED_WATCHLIST_INPUT_DIR}/"):
        return
    if hasattr(backend, "aexecute"):
        import shlex

        await backend.aexecute(f"rm -f -- {shlex.quote(rel_path)}")
        return
    if hasattr(backend, "files") and isinstance(backend.files, dict):
        backend.files.pop(rel_path, None)


async def _write_backend_text(backend: Any, rel_path: str, text: str) -> None:
    if hasattr(backend, "awrite_text"):
        wrote = await backend.awrite_text(rel_path, text)
        if wrote is False:
            raise RuntimeError(f"awrite_text returned False for {rel_path}")
    elif hasattr(backend, "awrite"):
        await backend.awrite(rel_path, text)
    elif hasattr(backend, "write"):
        backend.write(rel_path, text)
    else:
        raise RuntimeError("Unsupported sandbox backend interface")


def _is_company_home_workspace(workspace_id: str | None) -> bool:
    ws = str(workspace_id or "").strip()
    if not ws:
        return True
    if ws.lower() == "home":
        return True
    try:
        from src.server.database.home_workspace import get_home_workspace_id

        return ws == str(get_home_workspace_id(COMPANY_SYSTEM_USER_ID))
    except Exception:
        return False


def _minimize_company_for_task_input(comp: Mapping[str, Any]) -> dict[str, Any] | None:
    """Project a company record strictly to fields read by Richard's two skill scripts.

    Fields read by ``screen_movers.py`` / ``richard_earnings.py``:
    ``ticker``, ``name``, ``tier``, ``market``, ``peer_group``, ``sheet_section``,
    ``peers``, ``etfs``, ``aliases.search_names``, ``aliases.earnings_tracker``,
    ``earnings.group``, ``earnings.fiscal_year_end``, ``earnings.note``.

    Excludes unused and personal fields (``note``, ``tags``, ``ir_url``, ``adr``,
    ``is_private``, ``schedule_hint``, ``workspace``, ``task_overrides``, etc.).
    """
    ticker = str(comp.get("ticker") or "").strip().upper()
    if not ticker:
        return None
    tier = str(comp.get("tier") or "watch").strip().lower()
    if tier not in ("core", "watch", "radar"):
        tier = "watch"
    entry: dict[str, Any] = {
        "ticker": ticker,
        "name": str(comp.get("name") or ticker).strip() or ticker,
        "tier": tier,
    }
    market = str(comp.get("market") or "").strip().upper()
    if market:
        entry["market"] = market
    peer_group = str(comp.get("peer_group") or "").strip()
    if peer_group:
        entry["peer_group"] = peer_group
    sheet_section = str(comp.get("sheet_section") or "").strip()
    if sheet_section:
        entry["sheet_section"] = sheet_section

    peers = [str(p).strip() for p in (comp.get("peers") or []) if str(p or "").strip()]
    if peers:
        entry["peers"] = peers
    etfs = [str(e).strip() for e in (comp.get("etfs") or []) if str(e or "").strip()]
    if etfs:
        entry["etfs"] = etfs

    raw_aliases = comp.get("aliases") if isinstance(comp.get("aliases"), Mapping) else {}
    aliases: dict[str, Any] = {}
    raw_sn = raw_aliases.get("search_names")
    if isinstance(raw_sn, list):
        sn = [str(s).strip() for s in raw_sn if str(s or "").strip()]
        if sn:
            aliases["search_names"] = sn
    et = str(raw_aliases.get("earnings_tracker") or "").strip()
    if et:
        aliases["earnings_tracker"] = et
    if aliases:
        entry["aliases"] = aliases

    raw_earnings = comp.get("earnings") if isinstance(comp.get("earnings"), Mapping) else {}
    earnings: dict[str, Any] = {}
    grp = str(raw_earnings.get("group") or "").strip().upper()
    if grp:
        earnings["group"] = grp
    fye = str(raw_earnings.get("fiscal_year_end") or "").strip()
    if fye:
        earnings["fiscal_year_end"] = fye
    # The schedule note (fiscal year end, reporting cadence) labels the quarter
    # in the earnings scan; it lives under ``earnings``, apart from a member's
    # own top-level ``note``, which stays out of the task input.
    enote = str(raw_earnings.get("note") or "").strip()
    if enote:
        earnings["note"] = enote
    if earnings:
        entry["earnings"] = earnings

    return entry


async def render_minimal_owner_watchlist_yaml(
    owner_user_id: str,
    *,
    conn: Any = None,
) -> str:
    """Render minimal YAML containing only fields read by Richard's two skills."""
    rows = await coverage_db.list_coverage_rows(owner_user_id, conn=conn)
    companies: list[dict[str, Any]] = []
    for row in rows:
        comp = row_to_company(row)
        minimal = _minimize_company_for_task_input(comp)
        if minimal is not None:
            companies.append(minimal)
    payload = {
        "schema_version": 1,
        "companies": companies,
    }
    return yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)


async def prepare_company_task_watchlist_input(
    automation: Mapping[str, Any],
    *,
    workspace_id: str | None = None,
    execution_id: str | None = None,
    backend: Any = None,
    notify_admins: bool = True,
    gateway_send_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    admin_ids_fn: Callable[[], Awaitable[Sequence[str]]] | None = None,
    conn: Any = None,
) -> TaskWatchlistPrepResult:
    """Write the bound owner's minimal 3-tier personal watchlist into a per-run isolated file.

    - Writes to ``state/watchlist_input/<run_id>.yaml`` and prunes only stale files older than
      24 hours so concurrent runs never delete each other's active input files.
    - Never writes personal watchlist data into shared company ``Home``.
    - When the bound owner is missing, inactive, or cannot be verified, or when render/write fails,
      leaves no input file for this run and returns a ``wake_note`` explaining the exact status.
    """
    if not automation_uses_owner_watchlist(automation):
        return TaskWatchlistPrepResult(applicable=False, status="not_applicable")

    eff_ws_id = str(workspace_id or automation.get("workspace_id") or "").strip() or None
    resolution = await resolve_company_task_watchlist_owner(automation, conn=conn)

    async def _best_effort_prune_stale(existing_backend: Any = None) -> None:
        if existing_backend is None and (not eff_ws_id or _is_company_home_workspace(eff_ws_id)):
            return
        try:
            target_backend = existing_backend or await _resolve_workspace_sandbox_backend(
                str(eff_ws_id),
                user_id=str(automation.get("user_id") or COMPANY_SYSTEM_USER_ID),
                conn=conn,
            )
            await _prune_stale_isolated_watchlist_files(target_backend)
        except Exception as exc:
            logger.debug(
                "[DALTON_WATCHLIST] could not prune stale files in %s: %s",
                ISOLATED_WATCHLIST_INPUT_DIR,
                exc,
            )

    if not resolution.is_valid:
        notice = (
            await notify_admins_watchlist_owner_rebind(
                automation,
                resolution,
                gateway_send_fn=gateway_send_fn,
                admin_ids_fn=admin_ids_fn,
            )
            if notify_admins
            else None
        )
        await _best_effort_prune_stale(backend)
        admin_notified = bool(isinstance(notice, Mapping) and notice.get("notified"))
        notify_clause = (
            "已提示管理员重新绑定观察名单负责人"
            if admin_notified
            else "未能通知管理员，请管理员在任务设置中绑定观察名单负责人"
        )
        wake_note = (
            "<watchlist_owner_notice>\n"
            f"status: {resolution.status}\n"
            f"reason: {resolution.reason or resolution.status}\n"
            f"本次公司任务运行已跳过个人观察名单部分，{notify_clause}；"
            "本轮无可用输入文件，按技能跳过分支直接提交说明后结束。\n"
            "</watchlist_owner_notice>"
        )
        return TaskWatchlistPrepResult(
            applicable=True,
            status=resolution.status,
            owner_user_id=None,
            input_rel_path=None,
            written=False,
            skipped_personal_watchlist=True,
            admin_notice=notice,
            wake_note=wake_note,
        )

    assert resolution.owner_user_id is not None
    if backend is None and _is_company_home_workspace(eff_ws_id):
        logger.warning(
            "[DALTON_WATCHLIST] refusing to write personal watchlist input into shared company Home "
            "(automation_id=%s workspace_id=%r)",
            automation.get("automation_id"),
            eff_ws_id,
        )
        return TaskWatchlistPrepResult(
            applicable=True,
            status="write_failed",
            owner_user_id=resolution.owner_user_id,
            input_rel_path=None,
            written=False,
            skipped_personal_watchlist=True,
            wake_note=(
                "<watchlist_owner_notice>\n"
                "status: write_failed\n"
                "reason: company_home_forbidden\n"
                "任务未绑定独立工作区，拒绝向共享公司 Home 写入个人观察名单；"
                "本次运行跳过个人观察名单部分。\n"
                "</watchlist_owner_notice>"
            ),
        )

    target_rel_path = isolated_watchlist_input_rel(execution_id)
    eff_backend: Any = backend
    try:
        if eff_backend is None:
            eff_backend = await _resolve_workspace_sandbox_backend(
                str(eff_ws_id),
                user_id=str(automation.get("user_id") or COMPANY_SYSTEM_USER_ID),
                conn=conn,
            )
        await _prune_stale_isolated_watchlist_files(eff_backend)
        yaml_text = await render_minimal_owner_watchlist_yaml(
            resolution.owner_user_id, conn=conn
        )
        await _write_backend_text(eff_backend, target_rel_path, yaml_text)
    except Exception as exc:
        logger.warning(
            "[DALTON_WATCHLIST] failed to prepare isolated watchlist input %s for automation=%s: %s",
            target_rel_path,
            automation.get("automation_id"),
            exc,
        )
        if eff_backend is not None:
            try:
                await _remove_isolated_watchlist_file(eff_backend, target_rel_path)
            except Exception as rm_exc:
                logger.debug(
                    "[DALTON_WATCHLIST] could not remove failed file %s: %s",
                    target_rel_path,
                    rm_exc,
                )
        return TaskWatchlistPrepResult(
            applicable=True,
            status="write_failed",
            owner_user_id=resolution.owner_user_id,
            input_rel_path=None,
            written=False,
            skipped_personal_watchlist=True,
            wake_note=(
                "<watchlist_owner_notice>\n"
                "status: write_failed\n"
                f"reason: {type(exc).__name__}\n"
                "本轮个人观察名单输入文件渲染或写入失败，已跳过个人观察名单部分；"
                "本轮无可用输入文件，按技能跳过分支直接提交说明后结束。\n"
                "</watchlist_owner_notice>"
            ),
        )

    return TaskWatchlistPrepResult(
        applicable=True,
        status="ok",
        owner_user_id=resolution.owner_user_id,
        input_rel_path=target_rel_path,
        written=True,
        skipped_personal_watchlist=False,
        wake_note=(
            "<watchlist_input>\n"
            f"coverage_file: {target_rel_path}\n"
            "本轮已将观察名单负责人的个人观察名单（Core / Watch / Radar）写入上述本次运行专用隔离输入文件，"
            f"技能脚本仅通过 --coverage-file {target_rel_path} 读取该隔离输入文件。\n"
            "</watchlist_input>"
        ),
    )
