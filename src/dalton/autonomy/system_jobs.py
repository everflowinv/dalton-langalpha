# ruff: noqa: BLE001
"""Unified Dalton system jobs service (company, home, host, ops)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from croniter import croniter
import httpx
from fastapi import HTTPException
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src.dalton.access_tiers import get_user_tier, is_internal_or_admin
from src.dalton.coverage.identity import (
    _TICKER_FROM_AUTO_NAME_RE,
    CoverageIdentityUnavailableError,
)
from src.dalton.services.company_automations import (
    automation_history_context,
    get_current_history_context,
)
from src.dalton.autonomy.schedule import (
    build_global_director_specs,
    list_all_user_automations,
    schedule_dalton_automation_helper,
    user_automations_lock,
)
from src.dalton.autonomy.tracking import (
    _SYSTEM_JOB_VIEWER_USER_ID,
    disable_tracking,
    enable_tracking,
    get_tracking_status,
    resolve_workspace_id_by_ticker,
)
from src.dalton.data_jobs.manifest import (
    DataTaskManifestEntry,
    load_data_task_manifest,
)
from src.dalton.llm.model_prefs import (
    DALTON_NOTIFY_ROUTES_KEY,
    is_dalton_weixin_user_target,
    load_bound_dm_targets,
    run_with_feishu_group_prefetch,
    validate_dalton_model_preferences,
    validate_dalton_notify_routes_for_user,
)
from src.llms.preferences import TuningError
from src.dalton.settings import (
    get_dalton_bridge_admin_token,
    get_dalton_bridge_base_url,
    get_dalton_config,
    get_deployment_timezone,
    is_coverage_units_enabled,
)
from src.server.database import automation as auto_db
from src.server.database import automation_executions as exec_db
from src.server.database.home_workspace import is_home_id, is_home_row
from src.server.database.pool import get_db_connection
from src.server.utils.api import raise_not_found
from src.server.database.user import (
    get_user_preferences,
    invalidate_user_prefs_cache,
    lock_user_preferences,
    upsert_user_preferences,
)
from src.server.services.automation_scheduler import AutomationScheduler
from src.server.services.automations import lifecycle as auto_lifecycle

logger = logging.getLogger(__name__)

HOME_JOB_TITLES: dict[str, str] = {
    "dalton-earnings-calendar": "财报日历扫描",
    "dalton-director-daily": "研究总监每日晨会",
    "dalton-director-weekly": "研究总监每周复盘",
    "dalton-data-health": "数据地图每日体检",
}

DEFAULT_OPS_JOBS: list[dict[str, Any]] = [
    {
        "key": "ops-db-backup",
        "kind": "ops_db_backup",
        "title": "数据库备份",
        "description": "宿主机 launchd 定时备份 PostgreSQL 数据库",
    },
    {
        "key": "ops-backend-watchdog",
        "kind": "ops_backend_watchdog",
        "title": "后端看门狗",
        "description": "宿主机 launchd 监控后端与桥接服务健康状态",
    },
]

_TRACKING_STATUS_TO_JOB_STATUS: dict[str, str] = {
    "enabled": "on",
    "disabled": "off",
    "incomplete": "partial",
}


def is_pm_user(user_id: str) -> bool:
    """Return True if ``user_id`` is an administrator (``dalton_user_roles`` in multi-user auth, default local user in ``oss``)."""
    from src.dalton.access_tiers import is_admin_user_sync

    return is_admin_user_sync(user_id, include_config_defaults=True)


async def is_pm_user_async(user_id: str) -> bool:
    """Async administrator check via ``access_tiers.is_admin_user``."""
    from src.dalton.access_tiers import is_admin_user

    return await is_admin_user(user_id, include_config_defaults=True)


def require_pm_user(user_id: str) -> None:
    """Raise ``PermissionError`` if Dalton is disabled or ``user_id`` is not an administrator."""
    cfg = get_dalton_config()
    if not cfg.enabled:
        raise PermissionError("Dalton mode disabled")
    if not is_pm_user(user_id):
        raise PermissionError("Only PM users may perform this action")


async def require_pm_user_async(user_id: str) -> None:
    """Async counterpart of :func:`require_pm_user`."""
    cfg = get_dalton_config()
    if not cfg.enabled:
        raise PermissionError("Dalton mode disabled")
    if not await is_pm_user_async(user_id):
        raise PermissionError("Only PM users may perform this action")


def _iso_or_none(val: Any) -> str | None:
    if val is None:
        return None
    if hasattr(val, "isoformat"):
        return val.isoformat()
    s = str(val).strip()
    return s or None


def _summarize_last_execution(
    last_exec: dict[str, Any] | None,
    *,
    kind: str = "",
) -> tuple[str | None, str | None]:
    """Return ``(last_run_at_iso, last_result_text)`` from an automation's ``last_execution``."""
    if not isinstance(last_exec, dict) or not last_exec:
        return None, None
    ts = (
        last_exec.get("completed_at")
        or last_exec.get("started_at")
        or last_exec.get("created_at")
        or last_exec.get("scheduled_at")
    )
    ts_str = _iso_or_none(ts)
    st = str(last_exec.get("status") or "").strip().lower()
    skip_reason = str(last_exec.get("skip_reason") or "").strip().lower()
    excerpt = str(last_exec.get("excerpt") or "").strip()
    err_msg = str(
        last_exec.get("error_message")
        or last_exec.get("failure_reason")
        or last_exec.get("error")
        or ""
    ).strip()

    if st == "completed":
        from src.dalton.services.execution_delivery_status import (
            format_execution_delivery_note,
            resolve_execution_delivery_summary,
            strip_synced_delivery_excerpt_suffix,
        )

        delivery_note = format_execution_delivery_note(last_exec, lang="zh")
        if delivery_note:
            return ts_str, delivery_note
        cleaned_excerpt = (
            strip_synced_delivery_excerpt_suffix(excerpt) or ""
            if resolve_execution_delivery_summary(last_exec)
            else excerpt
        )
        return ts_str, (cleaned_excerpt[:80] if cleaned_excerpt else "执行完成")
    if st == "skipped":
        if kind == "data_health" and skip_reason in ("", "precheck", "skip"):
            reason_text = str(last_exec.get("reason") or excerpt or err_msg or "").strip()
            lower_reason = reason_text.lower()
            if "timeout" in lower_reason or "超时" in reason_text:
                return ts_str, "体检超时"
            if (
                "失败" in reason_text
                or "异常" in reason_text
                or "error" in lower_reason
                or "failed" in lower_reason
            ):
                if reason_text.startswith("体检失败："):
                    return ts_str, reason_text[:80]
                detail = reason_text.split("：", 1)[1].strip() if "：" in reason_text else reason_text
                return ts_str, f"体检失败：{detail}"[:80]
            if reason_text.startswith(("体检完成", "数据地图体检完成")):
                return ts_str, reason_text.removeprefix("数据地图")[:80]
            if lower_reason.startswith("data_health completed"):
                suffix = reason_text[len("data_health completed") :].strip()
                return ts_str, (f"体检完成 {suffix}"[:80] if suffix else "体检完成")
            if reason_text:
                return ts_str, reason_text[:80]
            return ts_str, f"已跳过（{skip_reason or 'skip'}）"
        if skip_reason == "precheck":
            return ts_str, "预检完成（无新信号跳过）"
        return ts_str, f"已跳过（{skip_reason or 'skip'}）"
    if st == "failed":
        return ts_str, f"失败：{err_msg[:80]}" if err_msg else "执行失败"
    if st in ("running", "pending", "waiting"):
        return ts_str, "运行中"
    return ts_str, st or None


async def _call_host_bridge(
    method: str,
    path: str,
    *,
    timeout_s: float = 8.0,
) -> tuple[int, dict[str, Any] | None]:
    """Call the host-side researchdata bridge with token authentication."""
    from src.dalton.capabilities import CapabilityId, has_capability

    if not has_capability(CapabilityId.RESEARCHDATA_BRIDGE):
        return 503, {"ok": False, "error": "capability_disabled"}
    base_url = get_dalton_bridge_base_url().rstrip("/")
    if not base_url:
        return 503, {"ok": False, "error": "bridge_unconfigured"}
    token = get_dalton_bridge_admin_token()
    url = f"{base_url}{path}"
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["X-Dalton-Bridge-Token"] = token
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        resp = await client.request(method.upper(), url, headers=headers)
        try:
            payload = resp.json()
        except Exception:
            payload = None
        return resp.status_code, (payload if isinstance(payload, dict) else None)


OPS_STATUS_SCHEMA_VERSION = 1
DEFAULT_OPS_STATUS_MAX_AGE_SECONDS = 300
MAX_OPS_STATUS_FUTURE_SKEW_SECONDS = 60
_OPS_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})


def is_ops_jobs_via_bridge_enabled() -> bool:
    """Return True when ``DALTON_OPS_JOBS_VIA_BRIDGE`` rollback switch is enabled."""
    raw = os.getenv("DALTON_OPS_JOBS_VIA_BRIDGE", "").strip().lower()
    return raw in _OPS_TRUTHY_VALUES


def resolve_ops_status_file_path() -> Path:
    """Resolve the ``ops_jobs_status.json`` path read by the backend."""
    explicit = os.getenv("DALTON_OPS_STATUS_FILE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    var_dir = os.getenv("DALTON_BACKEND_VAR_DIR", "").strip() or "var/dalton"
    return Path(var_dir).expanduser() / "ops_jobs_status.json"


def get_ops_status_max_age_seconds() -> int:
    """Return maximum allowed age (seconds) for ``ops_jobs_status.json`` before rejection."""
    raw = os.getenv("DALTON_OPS_STATUS_MAX_AGE_SECONDS", "").strip()
    if raw:
        try:
            parsed = int(raw)
            if parsed >= 1:
                return parsed
        except ValueError:
            pass
        logger.warning(
            "[DALTON_SYSTEM_JOBS] Ignoring invalid DALTON_OPS_STATUS_MAX_AGE_SECONDS=%r; using %ds",
            raw,
            DEFAULT_OPS_STATUS_MAX_AGE_SECONDS,
        )
    return DEFAULT_OPS_STATUS_MAX_AGE_SECONDS


def _default_ops_jobs_map() -> dict[str, dict[str, Any]]:
    by_key: dict[str, dict[str, Any]] = {}
    for spec in DEFAULT_OPS_JOBS:
        by_key[spec["key"]] = {
            "key": spec["key"],
            "kind": spec["kind"],
            "scope": "ops",
            "title": spec["title"],
            "description": spec["description"],
            "status": "unknown",
            "last_run_at": None,
            "last_result": None,
            "next_run_at": None,
            "can_toggle": False,
            "can_run_now": False,
        }
    return by_key


_OPS_JOB_OPTIONAL_STR_FIELDS: tuple[str, ...] = (
    "kind",
    "title",
    "description",
    "status",
    "last_run_at",
    "last_result",
    "next_run_at",
)


def _optional_clean_str(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    cleaned = val.strip()
    return cleaned or None


def _validate_ops_job_entry(item: Any) -> bool:
    """Return True when a status-file job item has a valid non-empty key and strictly ``str | None`` fields."""
    if not isinstance(item, dict):
        return False
    raw_key = item.get("key")
    if not isinstance(raw_key, str) or not raw_key.strip():
        return False
    for field in _OPS_JOB_OPTIONAL_STR_FIELDS:
        val = item.get(field)
        if val is not None and not isinstance(val, str):
            return False
    return True


def _merge_ops_jobs_payload(
    by_key: dict[str, dict[str, Any]],
    raw_jobs: Any,
) -> list[dict[str, Any]]:
    if isinstance(raw_jobs, list):
        for item in raw_jobs:
            if not _validate_ops_job_entry(item):
                continue
            k = item["key"].strip()
            raw_status = _optional_clean_str(item.get("status"))
            st = (raw_status or "unknown").lower()
            if st not in ("on", "off", "partial", "unknown"):
                st = "unknown"
            target = by_key.get(k) or {
                "key": k,
                "kind": _optional_clean_str(item.get("kind")) or "ops",
                "scope": "ops",
                "title": _optional_clean_str(item.get("title")) or k,
                "description": _optional_clean_str(item.get("description")) or "",
                "can_toggle": False,
                "can_run_now": False,
            }
            target.update(
                {
                    "status": st,
                    "last_run_at": _optional_clean_str(item.get("last_run_at")),
                    "last_result": _optional_clean_str(item.get("last_result")),
                    "next_run_at": _optional_clean_str(item.get("next_run_at")),
                    "can_toggle": False,
                    "can_run_now": False,
                }
            )
            by_key[k] = target
    return list(by_key.values())


def _load_ops_jobs_from_status_file(
    status_path: Path | None = None,
    *,
    now: datetime | None = None,
    max_age_seconds: int | None = None,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Read and validate ``ops_jobs_status.json``; reject missing, malformed, or stale files."""
    path = status_path or resolve_ops_status_file_path()
    if not path.is_file():
        return None, "missing"
    try:
        raw_text = path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except Exception as exc:
        logger.warning("[DALTON_SYSTEM_JOBS] Failed to read ops status file %s: %s", path, exc)
        return None, "unreadable"
    if not isinstance(data, dict):
        logger.warning("[DALTON_SYSTEM_JOBS] Invalid ops status file %s: root must be object", path)
        return None, "invalid_schema"
    if data.get("schema_version") != OPS_STATUS_SCHEMA_VERSION:
        logger.warning(
            "[DALTON_SYSTEM_JOBS] Unsupported ops status schema_version=%r in %s",
            data.get("schema_version"),
            path,
        )
        return None, "unsupported_schema"

    raw_gen = data.get("generated_at")
    if not isinstance(raw_gen, str) or not raw_gen.strip():
        logger.warning("[DALTON_SYSTEM_JOBS] Missing generated_at in ops status file %s", path)
        return None, "missing_generated_at"
    try:
        gen_dt = datetime.fromisoformat(raw_gen.strip().replace("Z", "+00:00"))
    except (ValueError, OverflowError):
        logger.warning("[DALTON_SYSTEM_JOBS] Invalid generated_at=%r in %s", raw_gen, path)
        return None, "invalid_generated_at"
    if gen_dt.tzinfo is None:
        logger.warning("[DALTON_SYSTEM_JOBS] Naive generated_at=%r rejected in %s", raw_gen, path)
        return None, "naive_generated_at"

    try:
        now_utc = (now or datetime.now(UTC)).astimezone(UTC)
        gen_utc = gen_dt.astimezone(UTC)
    except (ValueError, OverflowError):
        logger.warning(
            "[DALTON_SYSTEM_JOBS] Out-of-range generated_at=%r in %s",
            raw_gen,
            path,
        )
        return None, "invalid_generated_at"
    age_s = (now_utc - gen_utc).total_seconds()
    eff_max_age = (
        max(1, int(max_age_seconds))
        if max_age_seconds is not None
        else get_ops_status_max_age_seconds()
    )
    raw_ttl = data.get("ttl_seconds")
    if isinstance(raw_ttl, int) and not isinstance(raw_ttl, bool) and raw_ttl >= 1:
        eff_max_age = min(eff_max_age, raw_ttl)

    if age_s > eff_max_age:
        logger.warning(
            "[DALTON_SYSTEM_JOBS] Rejecting stale ops status file %s (age=%.1fs > max_age=%ds)",
            path,
            age_s,
            eff_max_age,
        )
        return None, "stale"
    if age_s < -MAX_OPS_STATUS_FUTURE_SKEW_SECONDS:
        logger.warning(
            "[DALTON_SYSTEM_JOBS] Rejecting future-dated ops status file %s (skew=%.1fs)",
            path,
            -age_s,
        )
        return None, "future_timestamp"

    raw_jobs = data.get("jobs")
    if not isinstance(raw_jobs, list):
        logger.warning("[DALTON_SYSTEM_JOBS] Invalid ops status file %s: jobs must be a list", path)
        return None, "invalid_jobs"
    for idx, item in enumerate(raw_jobs):
        if not _validate_ops_job_entry(item):
            logger.warning(
                "[DALTON_SYSTEM_JOBS] Invalid job entry at index %d in ops status file %s",
                idx,
                path,
            )
            return None, "invalid_job_entry"
    return raw_jobs, None


MONITOR_PUBLISH_ISSUE_STATUSES: tuple[str, ...] = (
    "failed",
    "partial_failed",
    "disabled",
)


async def _fetch_monitor_publish_ops_job(
    *,
    lookback_hours: int = 24,
) -> dict[str, Any] | None:
    """Summarize recent terminal monitor publish issues directly from backend PostgreSQL.

    Uses the backend's existing ``get_db_connection()`` pool with no extra DSN configuration.
    Excludes normal cross-run ``superseded`` rows; includes ``failed``, ``partial_failed``,
    and ``disabled``. Returns ``None`` when ``DATA_JOBS`` capability is disabled or the
    DB pool is unavailable (e.g. isolated unit tests).
    """
    from src.dalton.capabilities import CapabilityId, has_capability

    if not has_capability(CapabilityId.DATA_JOBS):
        return None
    hours = max(1, int(lookback_hours))
    try:
        async with get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT run_id::text AS run_id,
                           job_key,
                           monitor_publish_status,
                           completed_at,
                           monitor_publish_detail->>'last_error' AS last_error
                      FROM dalton_data_task_runs
                     WHERE monitor_publish_status IN ('failed', 'partial_failed', 'disabled')
                       AND COALESCE(completed_at, updated_at) >= NOW() - make_interval(hours => %s)
                     ORDER BY COALESCE(completed_at, updated_at) DESC
                     LIMIT 20
                    """,
                    (hours,),
                )
                rows = await cur.fetchall()
    except Exception as exc:
        logger.debug(
            "[DALTON_SYSTEM_JOBS] Skipping backend DB monitor publish ops status: %s",
            exc,
        )
        return None

    filtered = [
        r
        for r in (rows or [])
        if isinstance(r, Mapping)
        and str(r.get("monitor_publish_status") or "").strip() in MONITOR_PUBLISH_ISSUE_STATUSES
    ]
    issues = [
        {
            "run_id": str(r.get("run_id") or ""),
            "job_key": str(r.get("job_key") or ""),
            "monitor_publish_status": str(r.get("monitor_publish_status") or ""),
            "completed_at": _iso_or_none(r.get("completed_at")),
            "last_error": str(r.get("last_error") or "").strip() or None,
        }
        for r in filtered[:10]
    ]
    if not filtered:
        status = "on"
        last_run_at = None
        last_result = "健康（无终态发布失败）"
    else:
        status = "partial"
        last_run_at = _iso_or_none(filtered[0].get("completed_at"))
        summary_items = [
            f"{r.get('job_key')}({r.get('monitor_publish_status')})"
            for r in filtered[:5]
        ]
        last_result = f"近 {hours}h 异常 {len(filtered)} 条：" + "，".join(summary_items)
    return {
        "key": "ops-monitor-publish",
        "kind": "ops_monitor_publish",
        "scope": "ops",
        "title": "看板发布核验",
        "description": "汇总数据任务看板发布终态失败或禁用记录（排除正常取代 superseded）",
        "status": status,
        "last_run_at": last_run_at,
        "last_result": last_result,
        "next_run_at": None,
        "can_toggle": False,
        "can_run_now": False,
        "issue_count": len(filtered),
        "issues": issues,
    }


def _append_or_replace_ops_job(
    jobs: list[dict[str, Any]], extra: dict[str, Any] | None
) -> list[dict[str, Any]]:
    if extra is None:
        return jobs
    out = [item for item in jobs if item.get("key") != extra.get("key")]
    out.append(extra)
    return out


async def _fetch_ops_jobs() -> list[dict[str, Any]]:
    """Build the ``ops`` scope read-only job entries.

    Gated on ``is_ops_jobs_enabled()`` (Everflow defaults on, Core defaults off):
    - When disabled, always returns ``[]``.
    - When enabled:
      * When ``DALTON_OPS_JOBS_VIA_BRIDGE=true`` (emergency rollback), queries
        the host bridge ``GET /jobs/ops`` (returning ``[]`` if bridge capability is off).
      * Otherwise (default), reads ``var/dalton/ops_jobs_status.json`` exported by
        ``com.dalton.ops-status-exporter``, rejecting stale or malformed files
        as ``status="unknown"`` without calling the bridge.
      * Appends ``ops-monitor-publish`` directly from the backend's existing
        PostgreSQL connection (no extra DSN config required).
    """
    from src.dalton.capabilities import CapabilityId, has_capability, is_ops_jobs_enabled

    if not is_ops_jobs_enabled():
        return []

    by_key = _default_ops_jobs_map()
    if is_ops_jobs_via_bridge_enabled():
        if not has_capability(CapabilityId.RESEARCHDATA_BRIDGE):
            return []
        jobs: list[dict[str, Any]]
        try:
            status_code, data = await _call_host_bridge("GET", "/jobs/ops", timeout_s=5.0)
            if status_code == 200 and isinstance(data, dict):
                jobs = _merge_ops_jobs_payload(by_key, data.get("jobs"))
            else:
                jobs = list(by_key.values())
        except Exception as exc:
            logger.debug("[DALTON_SYSTEM_JOBS] Host bridge ops jobs unreachable: %s", exc)
            jobs = list(by_key.values())
        return _append_or_replace_ops_job(jobs, await _fetch_monitor_publish_ops_job())

    raw_jobs, err_reason = _load_ops_jobs_from_status_file()
    if raw_jobs is not None:
        jobs = _merge_ops_jobs_payload(by_key, raw_jobs)
    else:
        if err_reason == "stale":
            for entry in by_key.values():
                entry["last_result"] = "状态文件已过期"
        jobs = list(by_key.values())
    return _append_or_replace_ops_job(jobs, await _fetch_monitor_publish_ops_job())


def _build_home_job_entry(
    spec: dict[str, Any],
    row: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build a single ``home`` scope system job entry from its spec and ``automations`` row."""
    name = str(spec["name"])
    meta = spec.get("metadata") if isinstance(spec.get("metadata"), dict) else {}
    kind = str(meta.get("dalton_kind") or name.removeprefix("dalton-").replace("-", "_"))
    title = HOME_JOB_TITLES.get(name, str(spec.get("description") or name))

    row_status = str(row.get("status") or "").strip().lower() if row else "missing"
    if row and row_status == "active":
        status = "on"
    elif not row or row_status in ("paused", "disabled"):
        status = "off"
    else:
        status = "partial"

    row_meta = (row.get("metadata") if row and isinstance(row.get("metadata"), dict) else None) or {}
    paused_by_user = bool(row_meta.get("paused_by_user"))

    last_exec = row.get("last_execution") if row and isinstance(row.get("last_execution"), dict) else None
    exec_ts, last_result = _summarize_last_execution(last_exec, kind=kind)
    last_run_at = _iso_or_none(row.get("last_run_at")) if row else None
    if not last_run_at:
        last_run_at = exec_ts
    next_run_at = _iso_or_none(row.get("next_run_at")) if row and status == "on" else None

    return {
        "key": name,
        "kind": kind,
        "scope": "home",
        "title": title,
        "description": str((row.get("description") if row else None) or spec.get("description") or title),
        "schedule": str((row.get("cron_expression") if row else None) or spec.get("cron_expression") or ""),
        "timezone": str((row.get("timezone") if row else None) or spec.get("timezone") or get_deployment_timezone()),
        "status": status,
        "enabled": status == "on",
        "paused_by_user": paused_by_user,
        "last_run_at": last_run_at,
        "last_result": last_result,
        "next_run_at": next_run_at,
        "can_toggle": True,
        "can_run_now": True,
        "automation_id": str(row["automation_id"]) if row and row.get("automation_id") else None,
    }


async def _discover_company_workspaces(
    user_id: str,
    automation_rows: list[dict[str, Any]],
) -> list[str]:
    """Return company workspace IDs for ``user_id`` from ``workspaces`` table + existing automations."""
    ws_ids: list[str] = []
    seen: set[str] = set()
    own_ws_ids: set[str] = set()
    try:
        async with get_db_connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                    SELECT workspace_id::text, name, metadata
                    FROM workspaces
                    WHERE user_id = %s
                      AND status <> 'deleted'
                    ORDER BY created_at ASC
                    """,
                (user_id,),
            )
            rows = await cur.fetchall()
            for r in rows or []:
                wid = str(r[0] or "").strip()
                wname = str(r[1] or "").strip()
                wmeta = r[2] if isinstance(r[2], dict) else {}
                if not wid or wid in seen:
                    continue
                if is_home_id(user_id, wid) or is_home_row(
                    {"workspace_id": wid, "name": wname, "metadata": wmeta}
                ):
                    continue
                seen.add(wid)
                own_ws_ids.add(wid)
                ws_ids.append(wid)
    except Exception as exc:
        logger.debug("[DALTON_SYSTEM_JOBS] Failed querying company workspaces: %s", exc)

    from src.dalton.settings import is_coverage_units_enabled
    from src.dalton.sharing import require_workspace_access

    if is_coverage_units_enabled():
        try:
            from src.dalton.database.coverage_units import list_coverage_units

            lead_units = await list_coverage_units(user_id, include_archived=False)
            for u in lead_units or []:
                if str(u.get("kind") or "") != "company":
                    continue
                wid = str(u.get("workspace_id") or "").strip()
                if not wid or wid in seen or is_home_id(user_id, wid):
                    continue
                seen.add(wid)
                ws_ids.append(wid)
        except Exception as exc:
            logger.debug("[DALTON_SYSTEM_JOBS] Failed querying lead company units: %s", exc)

    for r in automation_rows:
        if not isinstance(r, dict):
            continue
        name = str(r.get("name") or "").strip().lower()
        if not _TICKER_FROM_AUTO_NAME_RE.match(name):
            continue
        wid = str(r.get("workspace_id") or "").strip()
        if not wid or wid in seen or is_home_id(user_id, wid):
            continue
        if wid not in own_ws_ids:
            try:
                await require_workspace_access(wid, user_id, channel="web", need="read")
            except Exception:
                continue
        seen.add(wid)
        ws_ids.append(wid)
    return ws_ids


def _summarize_company_runs(company_rows: list[dict[str, Any]]) -> tuple[str | None, str | None, str | None]:
    """Compute ``(last_run_at, last_result, next_run_at)`` across a company's automation rows."""
    latest_run_at: str | None = None
    latest_result: str | None = None
    earliest_next_at: str | None = None

    for r in company_rows:
        if not isinstance(r, dict):
            continue
        last_exec = r.get("last_execution") if isinstance(r.get("last_execution"), dict) else None
        exec_ts, exec_res = _summarize_last_execution(last_exec)
        row_last = _iso_or_none(r.get("last_run_at")) or exec_ts
        if row_last and (latest_run_at is None or row_last > latest_run_at):
            latest_run_at = row_last
            latest_result = exec_res or "已运行"
        elif latest_result is None and exec_res:
            latest_result = exec_res

        if str(r.get("status") or "").lower() == "active":
            nxt = _iso_or_none(r.get("next_run_at"))
            if nxt and (earliest_next_at is None or nxt < earliest_next_at):
                earliest_next_at = nxt

    return latest_run_at, latest_result, earliest_next_at


async def _build_company_job_entry(
    user_id: str,
    workspace_id: str,
    automation_rows: list[dict[str, Any]],
    *,
    allow_registry_fallback: bool = False,
    viewer_user_id: str | None = None,
    owner_rows_by_uid: dict[str, list[dict[str, Any]]] | None = None,
    fetched_foreign_owners: set[str] | None = None,
    deferred_summaries: list[tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]] | None = None,
) -> dict[str, Any] | None:
    """Build a ``company`` scope system job entry by reusing ``tracking.get_tracking_status``."""
    from src.dalton.autonomy.tracking import resolve_workspace_tracking_owner
    from src.dalton.database.coverage_units import get_active_unit_by_workspace
    from src.dalton.settings import is_coverage_units_enabled

    caller_id = str(viewer_user_id or user_id or "").strip()
    task_owner = str(user_id or "").strip()
    active_unit: dict[str, Any] | None = None
    if is_coverage_units_enabled():
        try:
            active_unit = await get_active_unit_by_workspace(workspace_id)
            if active_unit is not None:
                lead_uid = str(
                    active_unit.get("lead_analyst_user_id")
                    or active_unit.get("owner_user_id")
                    or ""
                ).strip()
                if lead_uid:
                    task_owner = lead_uid
            else:
                resolved_owner = await resolve_workspace_tracking_owner(workspace_id)
                if resolved_owner:
                    task_owner = resolved_owner
        except Exception as exc:
            logger.debug(
                "[DALTON_SYSTEM_JOBS] Task owner lookup failed for %s: %s",
                workspace_id,
                exc,
            )

    identity_unavailable = False
    try:
        tracking = await get_tracking_status(
            task_owner,
            workspace_id,
            viewer_user_id=viewer_user_id,
        )
    except CoverageIdentityUnavailableError as exc:
        logger.warning(
            "[DALTON_SYSTEM_JOBS] Coverage registry unavailable for company workspace %s: %s",
            workspace_id,
            exc,
        )
        if not allow_registry_fallback:
            raise
        identity_unavailable = True
        try:
            tracking = await get_tracking_status(
                task_owner,
                workspace_id,
                fallback_on_registry_error=True,
                viewer_user_id=viewer_user_id,
            )
        except Exception as fallback_exc:
            logger.debug(
                "[DALTON_SYSTEM_JOBS] Fallback company status failed for %s: %s",
                workspace_id,
                fallback_exc,
            )
            return {"_units_unavailable": True}
    except ValueError:
        return None
    except Exception as exc:
        logger.debug(
            "[DALTON_SYSTEM_JOBS] Skipping workspace %s in company jobs: %s",
            workspace_id,
            exc,
        )
        return None

    ticker = str(tracking.get("ticker") or "").strip().upper()
    raw_status = str(tracking.get("status") or "disabled")
    if raw_status == "not_applicable" or not ticker:
        return {"_units_unavailable": True} if identity_unavailable else None
    mapped_status = _TRACKING_STATUS_TO_JOB_STATUS.get(raw_status, "partial")

    caller_uid = str(user_id or "").strip()
    defer_summary = False
    if task_owner == caller_uid:
        owner_rows = automation_rows
    elif owner_rows_by_uid is not None and task_owner in owner_rows_by_uid:
        owner_rows = owner_rows_by_uid[task_owner]
        defer_summary = deferred_summaries is not None and (
            fetched_foreign_owners is not None and task_owner in fetched_foreign_owners
        )
    else:
        owner_rows = await list_all_user_automations(task_owner, name_prefix="dalton-")
        if owner_rows_by_uid is not None:
            owner_rows_by_uid[task_owner] = owner_rows
        if fetched_foreign_owners is not None:
            fetched_foreign_owners.add(task_owner)
            defer_summary = deferred_summaries is not None
    prefix = f"dalton-{ticker.lower()}-"
    company_rows = [
        r
        for r in owner_rows
        if isinstance(r, dict)
        and str(r.get("name") or "").strip().lower().startswith(prefix)
        and (not r.get("workspace_id") or str(r.get("workspace_id")) == str(workspace_id))
    ]
    if task_owner != caller_uid and not defer_summary and company_rows:
        from src.dalton.services.execution_delivery_status import (
            enrich_automations_with_delivery_summary,
        )

        await enrich_automations_with_delivery_summary(company_rows)
    can_manage = (
        is_pm_user(caller_id) or caller_id == task_owner
        if active_unit is not None
        else True
    )
    if defer_summary:
        last_run_at, last_result, next_run_at = None, None, None
    else:
        last_run_at, last_result, next_run_at = _summarize_company_runs(company_rows)
        if next_run_at is None:
            task_nexts = [
                str(t["next_run_at"])
                for t in (tracking.get("tasks") or [])
                if isinstance(t, dict) and t.get("status") == "active" and t.get("next_run_at")
            ]
            if task_nexts:
                next_run_at = min(task_nexts)

    entry: dict[str, Any] = {
        "key": f"company:{ticker}",
        "kind": "company_tracking",
        "scope": "company",
        "title": f"{ticker} 自动跟踪",
        "description": str(tracking.get("label") or ""),
        "schedule": "盯盘每 30 分钟 · 内部资料 11:00（部署时区）扫描，Core 每交易日、Watch 每周 · 涨跌 ±4% 触发",
        "workspace_id": str(workspace_id),
        "ticker": ticker,
        "tier": tracking.get("tier"),
        "timezone": tracking.get("timezone"),
        "status": mapped_status,
        "tracking_status": raw_status,
        "enabled": mapped_status == "on",
        "paused_by_user": bool(tracking.get("paused_by_user")),
        "last_run_at": last_run_at,
        "last_result": last_result,
        "next_run_at": next_run_at,
        "can_toggle": can_manage,
        "can_run_now": can_manage,
        "missing_tasks": tracking.get("missing_tasks") or [],
        "paused_tasks": tracking.get("paused_tasks") or [],
        "active_tasks": tracking.get("active_tasks") or [],
        "tasks": tracking.get("tasks") or [],
    }
    if defer_summary and deferred_summaries is not None:
        deferred_summaries.append((entry, company_rows, tracking))
    if identity_unavailable or tracking.get("identity_unavailable"):
        entry["_units_unavailable"] = True
    return entry


async def _discover_sector_units(
    user_id: str,
    *,
    degrade_on_error: bool = False,
    on_unavailable: list[bool] | None = None,
    include_all_for_pm: bool = False,
) -> list[dict[str, Any]]:
    """The user's active sector units with a workspace binding (P3, flag on + internal only)."""
    if not is_coverage_units_enabled():
        return []
    if not await is_internal_or_admin(user_id):
        return []
    try:
        from src.dalton.database.coverage_units import list_coverage_units

        lookup_uid = None if (include_all_for_pm and is_pm_user(user_id)) else user_id
        units = await list_coverage_units(lookup_uid, include_archived=False)
    except Exception as exc:
        logger.warning("[DALTON_SYSTEM_JOBS] sector unit lookup failed: %s", exc)
        if on_unavailable is not None:
            on_unavailable.append(True)
        if degrade_on_error:
            return []
        raise CoverageIdentityUnavailableError(
            "覆盖单元登记表暂时不可用，请稍后重试。"
        ) from exc
    return [
        dict(u)
        for u in units or []
        if str(u.get("kind") or "") == "sector" and u.get("workspace_id")
    ]


def _build_sector_job_entry(
    user_id: str,
    unit: dict[str, Any],
    automation_rows: list[dict[str, Any]],
    tracking: dict[str, Any],
) -> dict[str, Any]:
    """Build a ``sector`` scope system job entry from a sector unit's tracking status."""
    slug = str(unit.get("slug") or "").strip()
    display_name = str(unit.get("display_name") or slug).strip()
    raw_status = str(tracking.get("status") or "disabled")
    mapped_status = _TRACKING_STATUS_TO_JOB_STATUS.get(raw_status, "partial")

    prefix = f"dalton-sector-{slug.lower()}-"
    sector_rows = [
        r
        for r in automation_rows
        if isinstance(r, dict)
        and str(r.get("name") or "").strip().lower().startswith(prefix)
        and (not r.get("workspace_id") or str(r.get("workspace_id")) == str(unit.get("workspace_id")))
    ]
    last_run_at, last_result, next_run_at = _summarize_company_runs(sector_rows)
    if next_run_at is None:
        task_nexts = [
            str(t["next_run_at"])
            for t in (tracking.get("tasks") or [])
            if isinstance(t, dict) and t.get("status") == "active" and t.get("next_run_at")
        ]
        if task_nexts:
            next_run_at = min(task_nexts)

    lead_uid = str(
        unit.get("lead_analyst_user_id") or unit.get("owner_user_id") or ""
    ).strip()
    can_manage = (
        is_pm_user(user_id)
        or not lead_uid
        or lead_uid == str(user_id or "").strip()
    )

    return {
        "key": f"sector:{slug}",
        "kind": "sector_tracking",
        "scope": "sector",
        "title": f"{display_name} 行业自动跟踪",
        "description": str(tracking.get("label") or ""),
        "schedule": "议程到期每 2 小时（研究时区）· 内部资料每周六 11:00 增量扫描 · 不跑证券探针",
        "workspace_id": str(unit.get("workspace_id")),
        "unit_id": str(unit.get("unit_id") or "") or None,
        "sector_slug": slug,
        "subject_kind": "sector",
        "ticker": None,
        "timezone": tracking.get("timezone"),
        "status": mapped_status,
        "tracking_status": raw_status,
        "enabled": mapped_status == "on",
        "paused_by_user": bool(tracking.get("paused_by_user")),
        "last_run_at": last_run_at,
        "last_result": last_result,
        "next_run_at": next_run_at,
        "can_toggle": can_manage,
        "can_run_now": can_manage,
        "missing_tasks": tracking.get("missing_tasks") or [],
        "paused_tasks": tracking.get("paused_tasks") or [],
        "active_tasks": tracking.get("active_tasks") or [],
        "tasks": tracking.get("tasks") or [],
    }


async def _resolve_sector_unit_for_key(
    user_id: str,
    target: str,
    units: list[dict[str, Any]] | None = None,
    *,
    include_all_for_pm: bool = False,
) -> dict[str, Any]:
    """Resolve a sector key's target (slug or unit_id) to one of the user's bound sector units."""
    owned = (
        units
        if units is not None
        else await _discover_sector_units(
            user_id, include_all_for_pm=include_all_for_pm
        )
    )
    cleaned = str(target or "").strip()
    for u in owned:
        if str(u.get("slug") or "").strip().lower() == cleaned.lower():
            return u
        if str(u.get("unit_id") or "").strip().lower() == cleaned.lower():
            return u
    raise ValueError(f"未找到行业自动跟踪任务: sector:{cleaned}")


def _get_data_tasks_manifest_map() -> dict[str, DataTaskManifestEntry]:
    return load_data_task_manifest().by_job_key()


def _compute_next_data_task_cron_iso(cron_expr: str, tz_name: str) -> str | None:
    try:
        tz = ZoneInfo(tz_name or "UTC")
        base_local = datetime.now(UTC).astimezone(tz)
        next_local = croniter(cron_expr, base_local).get_next(datetime)
        if next_local.tzinfo is None:
            next_local = next_local.replace(tzinfo=tz)
        return next_local.astimezone(UTC).isoformat()
    except Exception:
        return None


def _parse_audit_history(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [dict(item) for item in raw if isinstance(item, Mapping)]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [dict(item) for item in parsed if isinstance(item, Mapping)]
        except Exception:
            pass
    return []


def _validate_data_task_cron_expr(cron_expr: str) -> str:
    if not isinstance(cron_expr, str) or not cron_expr.strip():
        raise ValueError(
            "非法 cron 表达式：cron_expr 必须为非空 5 段标准 cron 表达式（如 `30 7 * * 1-5`）"
        )
    cleaned = cron_expr.strip()
    if len(cleaned.split()) != 5 or not croniter.is_valid(cleaned):
        raise ValueError(
            f"非法 cron 表达式 `{cron_expr}`：必须为合法的 5 段标准 cron 表达式（如 `30 7 * * 1-5`）"
        )
    try:
        croniter(cleaned, datetime.now(UTC)).get_next(datetime)
    except Exception as exc:
        raise ValueError(
            f"非法 cron 表达式 `{cron_expr}`：必须为合法的 5 段标准 cron 表达式（如 `30 7 * * 1-5`）"
        ) from exc
    return cleaned


def _validate_data_task_timezone(tz_name: str) -> str:
    if not isinstance(tz_name, str) or not tz_name.strip():
        raise ValueError(
            "非法时区：timezone 必须为非空 IANA 时区名称（如 `Asia/Shanghai`、`America/New_York`）"
        )
    cleaned = tz_name.strip()
    try:
        ZoneInfo(cleaned)
    except Exception as exc:
        raise ValueError(
            f"非法时区 `{tz_name}`：必须为合法的 IANA 时区名称（如 `Asia/Shanghai`、`America/New_York`）"
        ) from exc
    return cleaned


def _default_seed_audit_history(
    enabled: bool = False,
    *,
    cron_expr: str | None = None,
    timezone: str | None = None,
) -> list[dict[str, Any]]:
    snap: dict[str, Any] = {"enabled": bool(enabled), "notify_routes": []}
    if cron_expr:
        snap["cron_expr"] = str(cron_expr).strip()
    if timezone:
        snap["timezone"] = str(timezone).strip()
    return [
        {
            "version": 1,
            "prev_version": None,
            "actor_user_id": "system:manifest_seed",
            "changed_at": "2026-11-07T00:00:00Z",
            "action": "seed",
            "changes": {},
            "snapshot": snap,
        }
    ]


def _find_audit_entry(
    audit_history: list[dict[str, Any]],
    version: int,
) -> dict[str, Any] | None:
    for item in reversed(audit_history):
        try:
            if int(item.get("version") or 0) == int(version):
                return item
        except (TypeError, ValueError):
            continue
    return None


def _summarize_data_task_run(
    run_row: Mapping[str, Any] | None,
) -> tuple[str | None, str | None, str | None]:
    if not isinstance(run_row, Mapping) or not run_row:
        return None, None, None
    ts = (
        run_row.get("completed_at")
        or run_row.get("started_at")
        or run_row.get("created_at")
        or run_row.get("scheduled_slot_utc")
    )
    ts_str = _iso_or_none(ts)
    st = str(run_row.get("status") or "").strip().lower()
    failure_reason = str(run_row.get("failure_reason") or "").strip()
    exit_code = run_row.get("exit_code")
    if st == "succeeded":
        from src.dalton.services.execution_delivery_status import (
            format_execution_delivery_note,
        )

        delivery_note = format_execution_delivery_note(run_row, lang="zh")
        if delivery_note:
            return ts_str, delivery_note, st
        return ts_str, "成功", st
    if st == "queued":
        return ts_str, "排队中", st
    if st in ("starting", "running"):
        return ts_str, "运行中", st
    if st == "cancelled":
        return ts_str, "已取消", st
    if st == "timed_out":
        return ts_str, (f"超时：{failure_reason[:60]}" if failure_reason else "运行超时"), st
    if st == "skipped_low_memory":
        return ts_str, "宿主机可用内存不足跳过", st
    if st in ("failed", "aborted"):
        if failure_reason:
            return ts_str, f"失败：{failure_reason[:60]}", st
        if exit_code is not None:
            return ts_str, f"失败 (exit={exit_code})", st
        return ts_str, "执行失败", st
    return ts_str, (st or None), (st or None)


def _build_data_job_entry(
    manifest_entry: DataTaskManifestEntry,
    def_row: Mapping[str, Any] | None = None,
    latest_run: Mapping[str, Any] | None = None,
    notify_routes: list[str] | None = None,
) -> dict[str, Any]:
    job_key = manifest_entry.job_key
    task_code = str((def_row or {}).get("task_code") or manifest_entry.task_code)
    title = str((def_row or {}).get("title") or manifest_entry.title)
    batch_no = int((def_row or {}).get("batch_no") or manifest_entry.batch_no)
    runner = str((def_row or {}).get("runner") or manifest_entry.runner)
    cron_expr = str((def_row or {}).get("cron_expr") or manifest_entry.cron_expr)
    tz_name = str((def_row or {}).get("timezone") or manifest_entry.timezone)
    enabled = (
        bool(def_row["enabled"])
        if isinstance(def_row, Mapping) and "enabled" in def_row
        else bool(manifest_entry.enabled)
    )
    paused_by_user = bool((def_row or {}).get("paused_by_user", False))
    notify_enabled = (
        bool(def_row["notify_enabled"])
        if isinstance(def_row, Mapping) and "notify_enabled" in def_row
        else bool(manifest_entry.notify_enabled)
    )
    consecutive_failures = int((def_row or {}).get("consecutive_failures") or 0)
    config_version = int((def_row or {}).get("config_version") or 1)
    active_version = int((def_row or {}).get("active_version") or 1)
    updated_by = (def_row or {}).get("updated_by")
    audit_history = (
        _parse_audit_history(def_row.get("audit_history"))
        if isinstance(def_row, Mapping) and def_row.get("audit_history") is not None
        else _default_seed_audit_history(enabled=enabled)
    )
    if not audit_history:
        audit_history = _default_seed_audit_history(enabled=enabled)

    active_entry = _find_audit_entry(audit_history, active_version)
    can_rollback = bool(
        active_entry is not None and active_entry.get("prev_version") is not None
    )

    if notify_routes is None:
        snap = (active_entry or {}).get("snapshot")
        if isinstance(snap, Mapping) and isinstance(snap.get("notify_routes"), list):
            effective_routes = [
                str(x).strip()
                for x in snap["notify_routes"]
                if isinstance(x, str) and str(x).strip()
            ]
        else:
            effective_routes = []
    else:
        effective_routes = [
            str(x).strip() for x in notify_routes if isinstance(x, str) and str(x).strip()
        ]

    last_run_at, last_result, last_run_status = _summarize_data_task_run(latest_run)
    next_run_at: str | None = (
        _compute_next_data_task_cron_iso(cron_expr, tz_name) if enabled else None
    )

    return {
        "key": f"data:{job_key}",
        "job_key": job_key,
        "task_code": task_code,
        "kind": "data_task",
        "scope": "data",
        "title": title,
        "description": f"公司公共数据任务 {task_code}（批次 {batch_no}，{runner} 执行）",
        "batch_no": batch_no,
        "runner": runner,
        "schedule": cron_expr,
        "timezone": tz_name,
        "status": "on" if enabled else "off",
        "enabled": enabled,
        "paused_by_user": paused_by_user,
        "notify_enabled": notify_enabled,
        "consecutive_failures": consecutive_failures,
        "config_version": config_version,
        "active_version": active_version,
        "updated_by": updated_by,
        "audit_history": audit_history,
        "notify_routes": effective_routes,
        "last_run_at": last_run_at,
        "last_result": last_result,
        "last_run_status": last_run_status,
        "next_run_at": next_run_at,
        "can_toggle": True,
        "can_run_now": bool(enabled),
        "can_rollback": can_rollback,
    }


def _extract_data_routes_from_model_pref(
    model_pref: Mapping[str, Any] | None,
) -> dict[str, list[str]]:
    if not isinstance(model_pref, Mapping):
        return {}
    raw_routes = model_pref.get("dalton_notify_routes")
    if not isinstance(raw_routes, Mapping):
        return {}
    out: dict[str, list[str]] = {}
    for k, v in raw_routes.items():
        if not isinstance(k, str):
            continue
        cleaned_k = k.strip()
        if cleaned_k.lower().startswith("data:") and isinstance(v, list):
            jk = cleaned_k.split(":", 1)[1].strip().lower()
            if jk:
                out[jk] = [
                    str(x).strip() for x in v if isinstance(x, str) and str(x).strip()
                ]
    return out


async def _read_pm_data_notify_routes_map(
    *,
    conn: Any = None,
) -> dict[str, list[str]]:
    from src.dalton.access_tiers import get_primary_admin_user_id

    pm_uid = await get_primary_admin_user_id(conn=conn)
    if not pm_uid:
        return {}
    try:
        if conn is not None:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT model_preference FROM user_preferences WHERE user_id = %s",
                    (pm_uid,),
                )
                row = await cur.fetchone()
                model_pref = (row or {}).get("model_preference") if isinstance(row, Mapping) else None
                return _extract_data_routes_from_model_pref(model_pref)
        prefs = await get_user_preferences(pm_uid)
        model_pref = (prefs or {}).get("model_preference") if isinstance(prefs, Mapping) else None
        return _extract_data_routes_from_model_pref(model_pref)
    except Exception:
        return {}


async def _fetch_data_system_jobs() -> list[dict[str, Any]]:
    """Fetch every registered ``data`` scope system job for internal/admin callers."""
    manifest_entries = load_data_task_manifest().tasks
    defs_by_key: dict[str, dict[str, Any]] = {}
    runs_by_key: dict[str, dict[str, Any]] = {}
    pm_routes_by_key: dict[str, list[str]] = {}
    deleted_job_keys: set[str] = set()

    try:
        async with get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT
                        job_key, task_code, title, batch_no, runner,
                        cron_expr, timezone, timeout_seconds, no_output_timeout_seconds,
                        notify_enabled, enabled, paused_by_user,
                        consecutive_failures, config_version, active_version,
                        updated_by, audit_history, updated_at,
                        notify_storage_mode, notify_routes
                    FROM dalton_data_task_defs
                    WHERE deleted_at IS NULL
                    ORDER BY batch_no ASC, task_code ASC, job_key ASC
                    """
                )
                def_rows = await cur.fetchall()
                for d_row in def_rows or []:
                    if isinstance(d_row, Mapping) and d_row.get("job_key"):
                        defs_by_key[str(d_row["job_key"])] = dict(d_row)

                await cur.execute(
                    """
                    SELECT job_key
                    FROM dalton_data_task_defs
                    WHERE deleted_at IS NOT NULL
                    """
                )
                for gone in await cur.fetchall() or []:
                    if isinstance(gone, Mapping) and gone.get("job_key"):
                        deleted_job_keys.add(str(gone["job_key"]))

                await cur.execute(
                    """
                    SELECT DISTINCT ON (job_key)
                        run_id, job_key, status, exit_code, failure_reason,
                        notify_status,
                        scheduled_slot_utc, started_at, completed_at, created_at
                    FROM dalton_data_task_runs
                    ORDER BY job_key, COALESCE(completed_at, started_at, created_at) DESC
                    """
                )
                run_rows = await cur.fetchall()
                for r_row in run_rows or []:
                    if isinstance(r_row, Mapping) and r_row.get("job_key"):
                        runs_by_key[str(r_row["job_key"])] = dict(r_row)

            if runs_by_key:
                from src.dalton.services.execution_delivery_status import (
                    enrich_executions_with_delivery_summary,
                )

                await enrich_executions_with_delivery_summary(
                    list(runs_by_key.values()), conn=conn
                )

            pm_routes_by_key = await _read_pm_data_notify_routes_map(conn=conn)
    except Exception as exc:
        logger.debug("[DALTON_SYSTEM_JOBS] data task DB query fallback to manifest: %s", exc)
        pm_routes_by_key = await _read_pm_data_notify_routes_map()

    out: list[dict[str, Any]] = []
    for entry in manifest_entries:
        jk = entry.job_key
        if jk in deleted_job_keys:
            continue
        def_row = defs_by_key.get(jk)
        routes = _data_task_routes_for_read(def_row, pm_routes_by_key.get(jk))
        out.append(
            _build_data_job_entry(
                entry,
                def_row,
                runs_by_key.get(jk),
                routes,
            )
        )
    return out


def _data_task_routes_for_read(
    def_row: Mapping[str, Any] | None,
    legacy_routes: list[str] | None,
) -> list[str] | None:
    """Routes from the row when storage is ``task_row``; otherwise the preference list."""
    if (
        isinstance(def_row, Mapping)
        and str(def_row.get("notify_storage_mode") or "legacy").strip() == "task_row"
    ):
        raw = def_row.get("notify_routes") or []
        if isinstance(raw, list):
            return [
                str(item).strip()
                for item in raw
                if isinstance(item, str) and str(item).strip()
            ]
        return []
    return legacy_routes


async def _fetch_single_data_system_job(
    job_key: str,
    *,
    conn: Any = None,
    pm_routes_override: list[str] | None = None,
) -> dict[str, Any]:
    manifest_map = _get_data_tasks_manifest_map()
    manifest_entry = manifest_map.get(job_key)
    if manifest_entry is None:
        raise ValueError(f"未知的数据任务键：data:{job_key}")

    def_row: dict[str, Any] | None = None
    latest_run: dict[str, Any] | None = None
    pm_routes: list[str] | None = pm_routes_override

    async def _query_on_conn(c: Any) -> None:
        nonlocal def_row, latest_run, pm_routes
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT
                    job_key, task_code, title, batch_no, runner,
                    cron_expr, timezone, timeout_seconds, no_output_timeout_seconds,
                    notify_enabled, enabled, paused_by_user,
                    consecutive_failures, config_version, active_version,
                    updated_by, audit_history, updated_at,
                    notify_storage_mode, notify_routes, deleted_at
                FROM dalton_data_task_defs
                WHERE job_key = %s
                """,
                (job_key,),
            )
            fetched_def = await cur.fetchone()
            if isinstance(fetched_def, Mapping):
                def_row = dict(fetched_def)

            await cur.execute(
                """
                SELECT
                    run_id, job_key, status, exit_code, failure_reason,
                    notify_status,
                    scheduled_slot_utc, started_at, completed_at, created_at
                FROM dalton_data_task_runs
                WHERE job_key = %s
                ORDER BY COALESCE(completed_at, started_at, created_at) DESC
                LIMIT 1
                """,
                (job_key,),
            )
            fetched_run = await cur.fetchone()
            if isinstance(fetched_run, Mapping):
                latest_run = dict(fetched_run)
                from src.dalton.services.execution_delivery_status import (
                    enrich_executions_with_delivery_summary,
                )

                await enrich_executions_with_delivery_summary([latest_run], conn=c)

        if pm_routes is None:
            row_routes = _data_task_routes_for_read(def_row, None)
            if (
                isinstance(def_row, Mapping)
                and str(def_row.get("notify_storage_mode") or "legacy").strip()
                == "task_row"
            ):
                pm_routes = row_routes or []
            else:
                routes_map = await _read_pm_data_notify_routes_map(conn=c)
                pm_routes = routes_map.get(job_key)

    try:
        if conn is not None:
            await _query_on_conn(conn)
        else:
            async with get_db_connection() as db_conn:
                await _query_on_conn(db_conn)
    except HTTPException:
        raise
    except Exception as exc:
        logger.debug(
            "[DALTON_SYSTEM_JOBS] single data task query fallback for %s: %s",
            job_key,
            exc,
        )
        if pm_routes is None:
            routes_map = await _read_pm_data_notify_routes_map()
            pm_routes = routes_map.get(job_key)

    # A database error leaves def_row empty and still falls back to the manifest.
    # A deleted row is hidden here, the same way the list omits it.
    if isinstance(def_row, Mapping) and def_row.get("deleted_at") is not None:
        raise_not_found("Automation")

    return _build_data_job_entry(manifest_entry, def_row, latest_run, pm_routes)


async def _ensure_and_lock_data_task_def_row(
    cur: Any,
    manifest_entry: DataTaskManifestEntry,
) -> dict[str, Any]:
    """Select the ``dalton_data_task_defs`` row ``FOR UPDATE``, seeding from manifest if absent."""
    await cur.execute(
        """
        SELECT
            job_key, task_code, title, batch_no, runner,
            cron_expr, timezone, timeout_seconds, no_output_timeout_seconds,
            notify_enabled, enabled, paused_by_user,
            consecutive_failures, config_version, active_version,
            updated_by, audit_history, updated_at, deleted_at,
            notify_storage_mode, notify_routes
        FROM dalton_data_task_defs
        WHERE job_key = %s
        FOR UPDATE
        """,
        (manifest_entry.job_key,),
    )
    row = await cur.fetchone()
    if isinstance(row, Mapping):
        return dict(row)

    seed_audit = _default_seed_audit_history(
        enabled=manifest_entry.enabled,
        cron_expr=manifest_entry.cron_expr,
        timezone=manifest_entry.timezone,
    )
    await cur.execute(
        """
        INSERT INTO dalton_data_task_defs (
            job_key, task_code, title, batch_no, runner,
            cron_expr, timezone, timeout_seconds, no_output_timeout_seconds,
            command_argv, workdir, required_secrets,
            notify_enabled, enabled, paused_by_user,
            consecutive_failures, config_version, active_version,
            audit_history, updated_at
        )
        VALUES (
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s,
            %s, %s, %s,
            %s, %s, FALSE,
            0, 1, 1,
            %s, NOW()
        )
        ON CONFLICT (job_key) DO NOTHING
        """,
        (
            manifest_entry.job_key,
            manifest_entry.task_code,
            manifest_entry.title,
            manifest_entry.batch_no,
            manifest_entry.runner,
            manifest_entry.cron_expr,
            manifest_entry.timezone,
            manifest_entry.timeout_seconds,
            manifest_entry.no_output_timeout_seconds,
            Jsonb(list(manifest_entry.command_argv)),
            manifest_entry.workdir,
            Jsonb(list(manifest_entry.required_secrets)),
            manifest_entry.notify_enabled,
            manifest_entry.enabled,
            Jsonb(seed_audit),
        ),
    )
    await cur.execute(
        """
        SELECT
            job_key, task_code, title, batch_no, runner,
            cron_expr, timezone, timeout_seconds, no_output_timeout_seconds,
            notify_enabled, enabled, paused_by_user,
            consecutive_failures, config_version, active_version,
            updated_by, audit_history, updated_at, deleted_at,
            notify_storage_mode, notify_routes
        FROM dalton_data_task_defs
        WHERE job_key = %s
        FOR UPDATE
        """,
        (manifest_entry.job_key,),
    )
    seeded = await cur.fetchone()
    if not isinstance(seeded, Mapping):
        raise RuntimeError(f"无法初始化数据任务定义行: {manifest_entry.job_key}")
    return dict(seeded)


async def _reject_enable_if_trial_run_active(
    cur: Any,
    job_key: str,
    *,
    current_enabled: bool,
    target_enabled: bool,
) -> None:
    """Reject enabling a disabled data task while a manual trial run is queued or running.

    Must be called inside a transaction that has already locked ``dalton_data_task_defs``
    ``FOR UPDATE`` so trial-run claim (`FOR SHARE`) and task enable are mutually exclusive.
    """
    if current_enabled or not target_enabled:
        return
    await cur.execute(
        """
        SELECT run_id
        FROM dalton_data_task_runs
        WHERE job_key = %s
          AND trigger_source = 'manual'
          AND status IN ('queued', 'starting', 'running')
        ORDER BY created_at DESC
        LIMIT 1
        """,
        (job_key,),
    )
    active_trial = await cur.fetchone()
    if isinstance(active_trial, Mapping) and active_trial.get("run_id"):
        trial_run_id = str(active_trial["run_id"])
        raise ValueError(f"试跑进行中（run_id={trial_run_id}），结束后再开启")
    if isinstance(active_trial, (tuple, list)) and active_trial and active_trial[0]:
        trial_run_id = str(active_trial[0])
        raise ValueError(f"试跑进行中（run_id={trial_run_id}），结束后再开启")


async def _write_pm_data_task_notify_route_in_tx(
    conn: Any,
    *,
    pm_user_id: str,
    job_key: str,
    notify_routes: list[str],
) -> None:
    """Persist ``dalton_notify_routes["data:<job_key>"]`` onto ``pm_user_id`` inside ``conn``'s transaction."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            INSERT INTO users (user_id, created_at, updated_at)
            VALUES (%s, NOW(), NOW())
            ON CONFLICT (user_id) DO NOTHING
            """,
            (pm_user_id,),
        )
    await upsert_user_preferences(
        user_id=pm_user_id,
        model_preference={
            "dalton_notify_routes": {
                f"data:{job_key}": list(notify_routes),
            }
        },
        conn=conn,
    )


async def record_auto_pruned_data_task_routes(
    conn: Any,
    *,
    actor_user_id: str,
    pruned_routes: Mapping[str, tuple[list[str], list[str]]],
) -> None:
    """Append ``action = "auto_prune_target"`` audit entries and bump versions when PM deletes a personal target."""
    if not pruned_routes:
        return
    manifest_map = _get_data_tasks_manifest_map()
    now_iso = datetime.now(UTC).isoformat()
    actor_uid = str(actor_user_id or "").strip()

    normalized_items: list[tuple[str, DataTaskManifestEntry, list[str], list[str]]] = []
    for raw_key, (old_routes, new_routes) in pruned_routes.items():
        jk = str(raw_key).strip().lower()
        if jk.startswith("data:"):
            jk = jk.split(":", 1)[1].strip().lower()
        manifest_entry = manifest_map.get(jk)
        if manifest_entry is not None:
            normalized_items.append(
                (jk, manifest_entry, list(old_routes), list(new_routes))
            )
    normalized_items.sort(key=lambda item: item[0])

    async with conn.cursor(row_factory=dict_row) as cur:
        for jk, manifest_entry, old_routes, new_routes in normalized_items:
            def_row = await _ensure_and_lock_data_task_def_row(cur, manifest_entry)
            old_ver = int(def_row.get("config_version") or 1)
            active_ver = int(def_row.get("active_version") or 1)
            cur_enabled = bool(def_row.get("enabled", False))
            cur_cron = str(def_row.get("cron_expr") or manifest_entry.cron_expr).strip()
            cur_tz = str(def_row.get("timezone") or manifest_entry.timezone).strip()
            history = _parse_audit_history(def_row.get("audit_history"))
            if not history:
                history = _default_seed_audit_history(
                    enabled=cur_enabled,
                    cron_expr=cur_cron,
                    timezone=cur_tz,
                )

            prune_snapshot: dict[str, Any] = {
                "enabled": cur_enabled,
                "notify_routes": list(new_routes),
                "cron_expr": cur_cron,
                "timezone": cur_tz,
            }

            new_ver = old_ver + 1
            entry = {
                "version": new_ver,
                "prev_version": active_ver,
                "actor_user_id": actor_uid,
                "changed_at": now_iso,
                "action": "auto_prune_target",
                "changes": {
                    "notify_routes": {
                        "old": list(old_routes),
                        "new": list(new_routes),
                    }
                },
                "snapshot": prune_snapshot,
            }
            updated_history = history + [entry]
            await cur.execute(
                """
                UPDATE dalton_data_task_defs
                SET
                    config_version = %s,
                    active_version = %s,
                    updated_by = %s,
                    audit_history = %s,
                    updated_at = NOW()
                WHERE job_key = %s
                """,
                (
                    new_ver,
                    new_ver,
                    actor_uid,
                    Jsonb(updated_history),
                    jk,
                ),
            )


async def _validate_data_task_weixin_route_change(
    *,
    actor_uid: str,
    pm_user_id: str,
    old_routes: Sequence[str],
    new_routes: Sequence[str],
    conn: Any,
) -> set[str] | None:
    """Enforce PM-only WeChat route changes and active binding checks for public data tasks.

    Returns ``bound_dm_targets`` when loaded (so callers can pass it directly to
    ``validate_dalton_model_preferences``), or ``None`` when no WeChat targets
    are involved.
    """
    old_wx_set = {
        t.strip()
        for t in old_routes
        if isinstance(t, str) and is_dalton_weixin_user_target(t)
    }
    new_wx_set = {
        t.strip()
        for t in new_routes
        if isinstance(t, str) and is_dalton_weixin_user_target(t)
    }
    if new_wx_set != old_wx_set and actor_uid != pm_user_id:
        raise PermissionError(
            "公共数据任务的个人微信推送目标仅可由首位管理员本人配置"
        )
    if not (old_wx_set or new_wx_set):
        return None
    bound_dm_targets = await load_bound_dm_targets(pm_user_id, conn=conn)
    added_wx = new_wx_set - old_wx_set
    if added_wx:
        unbound = sorted(t for t in added_wx if t not in bound_dm_targets)
        if unbound:
            raise ValueError(
                f"个人微信推送目标仅支持本人当前已连接的微信账号，未绑定或已失效：{', '.join(unbound)}"
            )
    return bound_dm_targets


async def rollback_data_task_config(
    actor_user_id: str,
    job_key: str,
    *,
    expected_config_version: int | None = None,
    target_version: int | None = None,
) -> dict[str, Any]:
    """Step backward along the ``prev_version`` chain for ``data:<job_key>`` and record a rollback snapshot."""
    actor_uid = str(actor_user_id or "").strip()
    if not actor_uid:
        raise ValueError("actor_user_id is required")

    actor_tier = await get_user_tier(actor_uid)
    if actor_tier not in ("admin", "internal"):
        raise PermissionError("仅内部成员可操作公司公共数据任务")

    raw_key = str(job_key or "").strip()
    norm_input = raw_key if raw_key.lower().startswith("data:") else f"data:{raw_key}"
    scope, target = classify_system_job_key(norm_input)
    if scope != "data":
        raise ValueError(f"仅公司公共数据任务支持按版本链回退: {job_key}")

    from src.dalton.access_tiers import get_primary_admin_user_id

    pm_user_id = await get_primary_admin_user_id()
    if not pm_user_id:
        raise RuntimeError("未配置主管理员，无法操作数据任务")

    manifest_entry = _get_data_tasks_manifest_map()[target]
    now_iso = datetime.now(UTC).isoformat()

    async with get_db_connection() as conn, conn.transaction():
        locked_prefs = await lock_user_preferences(pm_user_id, conn=conn)
        async with conn.cursor(row_factory=dict_row) as cur:
            def_row = await _ensure_and_lock_data_task_def_row(cur, manifest_entry)
            if def_row.get("deleted_at") is not None:
                raise HTTPException(
                    status_code=409,
                    detail="Restore the data task before rolling it back",
                )
            storage_mode = (
                str(def_row.get("notify_storage_mode") or "legacy").strip() or "legacy"
            )
            old_ver = int(def_row.get("config_version") or 1)
            if (
                expected_config_version is not None
                and int(expected_config_version) != old_ver
            ):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "config_version conflict: "
                        f"expected {expected_config_version}, found {old_ver}"
                    ),
                )
            active_ver = int(def_row.get("active_version") or 1)
            old_enabled = bool(def_row.get("enabled", False))
            old_cron = str(def_row.get("cron_expr") or manifest_entry.cron_expr).strip()
            old_tz = str(def_row.get("timezone") or manifest_entry.timezone).strip()
            history = _parse_audit_history(def_row.get("audit_history"))
            if not history:
                history = _default_seed_audit_history(
                    enabled=old_enabled,
                    cron_expr=old_cron,
                    timezone=old_tz,
                )

            active_entry = _find_audit_entry(history, active_ver)
            previous = None if active_entry is None else active_entry.get("prev_version")
            if isinstance(previous, bool) or not isinstance(previous, int):
                previous = None
            if target_version is not None:
                if previous is None or int(target_version) != previous:
                    raise HTTPException(
                        status_code=400,
                        detail="target_version must be the previous active version",
                    )
            elif active_entry is None or previous is None:
                raise ValueError("已处于最早配置版本，无法继续回退")
            target_ver = int(previous) if previous is not None else 0
            target_entry = _find_audit_entry(history, target_ver)
            if target_entry is None or not isinstance(target_entry.get("snapshot"), Mapping):
                raise ValueError("已处于最早配置版本，无法继续回退")

            target_snapshot = target_entry["snapshot"]
            restored_enabled = bool(target_snapshot.get("enabled", False))
            await _reject_enable_if_trial_run_active(
                cur,
                target,
                current_enabled=old_enabled,
                target_enabled=restored_enabled,
            )
            raw_target_routes = target_snapshot.get("notify_routes")
            restored_routes: list[str] | None = (
                [
                    str(x).strip()
                    for x in raw_target_routes
                    if isinstance(x, str) and str(x).strip()
                ]
                if isinstance(raw_target_routes, list)
                else None
            )
            has_target_notify_enabled = (
                "notify_enabled" in target_snapshot
                and target_snapshot.get("notify_enabled") is not None
            )
            if has_target_notify_enabled:
                restored_notify_enabled = bool(target_snapshot.get("notify_enabled"))
            else:
                restored_notify_enabled = bool(def_row.get("notify_enabled"))
            # A snapshot without a schedule (the seed, or one taken before the
            # schedule became editable) leaves the current schedule in place:
            # the manifest no longer owns these columns once the row exists.
            restored_cron = str(target_snapshot.get("cron_expr") or old_cron).strip()
            restored_tz = str(target_snapshot.get("timezone") or old_tz).strip()

            stored_routes_map = _extract_data_routes_from_model_pref(
                (locked_prefs or {}).get("model_preference")
                if isinstance(locked_prefs, Mapping)
                else None
            )
            if storage_mode == "task_row":
                raw_row_routes = def_row.get("notify_routes")
                old_routes: list[str] | None = (
                    [
                        str(x).strip()
                        for x in raw_row_routes
                        if isinstance(x, str) and str(x).strip()
                    ]
                    if isinstance(raw_row_routes, list)
                    else None
                )
                current_routes_for_wx = old_routes or []
            else:
                old_routes = (
                    stored_routes_map[target] if target in stored_routes_map else None
                )
                current_routes_for_wx = old_routes or []

            if restored_routes is not None:
                await _validate_data_task_weixin_route_change(
                    actor_uid=actor_uid,
                    pm_user_id=pm_user_id,
                    old_routes=current_routes_for_wx,
                    new_routes=restored_routes,
                    conn=conn,
                )

            old_notify_enabled = bool(def_row.get("notify_enabled"))
            routes_changed = (
                restored_routes is not None and restored_routes != old_routes
            )
            if (
                restored_notify_enabled != old_notify_enabled
                or routes_changed
            ) and actor_tier != "admin":
                raise PermissionError("仅管理员可回退公司公共数据任务的推送设置")

            rollback_changes: dict[str, Any] = {
                "enabled": {"old": old_enabled, "new": restored_enabled},
            }
            if restored_routes is not None:
                rollback_changes["notify_routes"] = {
                    "old": old_routes,
                    "new": restored_routes,
                }
            if old_cron != restored_cron or "cron_expr" in target_snapshot:
                rollback_changes["cron_expr"] = {
                    "old": old_cron,
                    "new": restored_cron,
                }
            if old_tz != restored_tz or "timezone" in target_snapshot:
                rollback_changes["timezone"] = {
                    "old": old_tz,
                    "new": restored_tz,
                }

            if (
                old_notify_enabled != restored_notify_enabled
                or has_target_notify_enabled
            ):
                rollback_changes["notify_enabled"] = {
                    "old": old_notify_enabled,
                    "new": restored_notify_enabled,
                }

            new_ver = old_ver + 1
            rollback_snapshot: dict[str, Any] = {
                "enabled": restored_enabled,
                "notify_routes": restored_routes,
                "cron_expr": restored_cron,
                "timezone": restored_tz,
            }
            if (
                storage_mode == "task_row"
                or has_target_notify_enabled
                or old_notify_enabled != restored_notify_enabled
            ):
                rollback_snapshot["notify_enabled"] = restored_notify_enabled
            rollback_entry = {
                "version": new_ver,
                "prev_version": target_entry.get("prev_version"),
                "restored_from_version": target_ver,
                "actor_user_id": actor_uid,
                "changed_at": now_iso,
                "action": "rollback",
                "changes": rollback_changes,
                "snapshot": rollback_snapshot,
            }
            updated_history = history + [rollback_entry]

            await cur.execute(
                """
                UPDATE dalton_data_task_defs
                SET
                    enabled = %s,
                    paused_by_user = %s,
                    cron_expr = %s,
                    timezone = %s,
                    config_version = %s,
                    active_version = %s,
                    updated_by = %s,
                    audit_history = %s,
                    updated_at = NOW()
                WHERE job_key = %s
                """,
                (
                    restored_enabled,
                    not restored_enabled,
                    restored_cron,
                    restored_tz,
                    new_ver,
                    new_ver,
                    actor_uid,
                    Jsonb(updated_history),
                    target,
                ),
            )

            if not restored_enabled:
                await cur.execute(
                    """
                    UPDATE dalton_data_task_runs
                    SET status = 'cancelled', updated_at = NOW()
                    WHERE job_key = %s AND status = 'queued'
                    """,
                    (target,),
                )

            if storage_mode == "task_row":
                if restored_routes is not None:
                    await cur.execute(
                        """
                        UPDATE dalton_data_task_defs
                        SET notify_enabled = %s,
                            notify_routes = %s,
                            updated_at = NOW()
                        WHERE job_key = %s
                        """,
                        (restored_notify_enabled, Jsonb(restored_routes), target),
                    )
                elif restored_notify_enabled != old_notify_enabled:
                    await cur.execute(
                        """
                        UPDATE dalton_data_task_defs
                        SET notify_enabled = %s,
                            updated_at = NOW()
                        WHERE job_key = %s
                        """,
                        (restored_notify_enabled, target),
                    )
            elif restored_notify_enabled != old_notify_enabled:
                await cur.execute(
                    """
                    UPDATE dalton_data_task_defs
                    SET notify_enabled = %s,
                        updated_at = NOW()
                    WHERE job_key = %s
                    """,
                    (restored_notify_enabled, target),
                )

        if storage_mode != "task_row" and restored_routes is not None:
            await _write_pm_data_task_notify_route_in_tx(
                conn,
                pm_user_id=pm_user_id,
                job_key=target,
                notify_routes=restored_routes,
            )
        job_entry = await _fetch_single_data_system_job(
            target,
            conn=conn,
            pm_routes_override=(
                None
                if storage_mode == "task_row" or restored_routes is None
                else restored_routes
            ),
        )

    await invalidate_user_prefs_cache(pm_user_id)
    return {
        "ok": True,
        "key": f"data:{target}",
        "restored_from_version": target_ver,
        "config_version": new_ver,
        "active_version": new_ver,
        "job": job_entry,
    }


def classify_system_job_key(key: str) -> tuple[str, str]:
    """Classify a system job key into ``(scope, normalized_target)``.

    Returns:
        - ``("home", "<automation_name>")`` for individual Home global tasks
        - ``("ops", "<ops_key>")`` for read-only ops jobs
        - ``("data", "<job_key>")`` for company-wide data tasks
        - ``("company", "<ticker_or_workspace_id>")`` for company tracking jobs
        - ``("sector", "<slug_or_unit_id>")`` for sector tracking jobs (P3)
    """
    cleaned = str(key or "").strip()
    if not cleaned:
        raise ValueError("任务 key 不能为空")
    lower = cleaned.lower()

    if lower in ("home", "home:all", "global"):
        raise ValueError(
            f"不支持批量全局任务别名 `{key}`，请指定单个全局任务 key（如 dalton-data-health）"
        )

    home_names = {str(s["name"]) for s in build_global_director_specs()}
    if lower in home_names:
        return "home", lower
    if lower.startswith("home:"):
        sub = lower.split(":", 1)[1].strip()
        if sub in home_names:
            return "home", sub
        raise ValueError(f"未找到全局任务: {key}")

    ops_keys = {item["key"] for item in DEFAULT_OPS_JOBS}
    if lower in ops_keys or lower.startswith(("ops-", "ops:")):
        norm_ops = lower.replace("ops:", "ops-")
        return "ops", norm_ops

    if lower.startswith("data:"):
        job_key = cleaned.split(":", 1)[1].strip().lower()
        manifest_map = _get_data_tasks_manifest_map()
        if not job_key or job_key not in manifest_map:
            raise ValueError(f"未知的数据任务键: {key}")
        return "data", job_key

    # 行业单元的 key 必须带 sector: 前缀：裸 slug 会落进公司分支、被当成
    # ticker 去解析（行业没有 ticker，P3 禁止从名称猜）。
    if lower.startswith("sector:"):
        target = cleaned.split(":", 1)[1].strip()
        if not target:
            raise ValueError("行业任务 key 缺少 slug 或 unit_id")
        return "sector", target

    if lower.startswith("company:"):
        target = cleaned.split(":", 1)[1].strip()
        if not target:
            raise ValueError("公司任务 key 缺少股票代码或工作区 ID")
        return "company", target

    return "company", cleaned


def _apply_caller_visibility(job: dict[str, Any], *, is_pm: bool) -> dict[str, Any]:
    """Adjust ``can_toggle``, ``can_run_now``, and ``log_tail`` visibility for non-PM callers."""
    is_self_earnings_cal = (
        job.get("scope") == "home"
        and str(job.get("key") or "").strip().lower() == "dalton-earnings-calendar"
    )
    if not is_pm and job.get("scope") in ("home", "host") and not is_self_earnings_cal:
        job["can_toggle"] = False
        job["can_run_now"] = False
    if not is_pm and job.get("scope") == "host":
        job.pop("log_tail", None)
    return job


async def list_system_jobs(user_id: str) -> dict[str, Any]:
    """Return the unified manifest of all system jobs across ``company``, ``home``, ``host``, ``ops``, and ``data``."""
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("user_id is required")

    pm = is_pm_user(uid)
    is_internal = await get_user_tier(uid) in ("admin", "internal")
    rows = await list_all_user_automations(uid, name_prefix="dalton-")
    from src.dalton.services.execution_delivery_status import (
        enrich_automations_with_delivery_summary,
    )

    await enrich_automations_with_delivery_summary(rows)
    by_name: dict[str, dict[str, Any]] = {}
    for r in rows:
        if isinstance(r, dict) and r.get("name"):
            r_name = str(r["name"]).strip()
            if r_name not in by_name:
                by_name[r_name] = r

    owner_rows_by_uid: dict[str, list[dict[str, Any]]] = {uid: rows}
    fetched_foreign_owners: set[str] = set()
    deferred_company_summaries: list[
        tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]
    ] = []

    company_ws_ids = await _discover_company_workspaces(uid, rows)
    company_jobs: list[dict[str, Any]] = []
    seen_tickers: set[str] = set()
    units_unavailable = False
    for wid in company_ws_ids:
        entry = await _build_company_job_entry(
            uid,
            wid,
            rows,
            allow_registry_fallback=True,
            viewer_user_id=uid,
            owner_rows_by_uid=owner_rows_by_uid,
            fetched_foreign_owners=fetched_foreign_owners,
            deferred_summaries=deferred_company_summaries,
        )
        if not entry:
            continue
        if entry.pop("_units_unavailable", False):
            units_unavailable = True
        ticker_val = str(entry.get("ticker") or "").strip()
        if not ticker_val:
            continue
        if ticker_val not in seen_tickers:
            seen_tickers.add(ticker_val)
            company_jobs.append(entry)

    home_specs = build_global_director_specs()
    home_jobs = [
        _apply_caller_visibility(_build_home_job_entry(spec, by_name.get(str(spec["name"]))), is_pm=pm)
        for spec in home_specs
    ]

    # 行业单元（P3）：开关关闭或非 internal/admin 直接返回空列表，不查注册表。
    # 校验调用者对单元工作区的当前 Web 读权限后才查跟踪状态，不可读单元完全跳过。
    from src.dalton.sharing import require_workspace_access

    sector_unavailable: list[bool] = []
    try:
        sector_units = await _discover_sector_units(
            uid,
            degrade_on_error=True,
            on_unavailable=sector_unavailable,
        )
    except CoverageIdentityUnavailableError:
        sector_units = []
        units_unavailable = True
    if sector_unavailable:
        units_unavailable = True
    pending_sector_items: list[tuple[dict[str, Any], str, dict[str, Any]]] = []
    for s_unit in sector_units:
        s_ws = str(s_unit.get("workspace_id") or "").strip()
        if not s_ws:
            continue
        try:
            s_ws_row = await require_workspace_access(
                s_ws, uid, channel="web", need="read"
            )
        except HTTPException as exc:
            if exc.status_code >= 500:
                units_unavailable = True
            continue
        except Exception:
            units_unavailable = True
            continue
        s_owner = (
            str(
                s_unit.get("lead_analyst_user_id")
                or s_unit.get("owner_user_id")
                or ""
            ).strip()
            or str((s_ws_row or {}).get("user_id") or "").strip()
            or uid
        )
        try:
            s_tracking = await get_tracking_status(
                s_owner, s_ws, viewer_user_id=uid
            )
        except CoverageIdentityUnavailableError:
            units_unavailable = True
            continue
        except ValueError:
            continue
        if str(s_tracking.get("subject_kind") or "") != "sector":
            continue
        if s_owner not in owner_rows_by_uid:
            owner_rows_by_uid[s_owner] = await list_all_user_automations(
                s_owner, name_prefix="dalton-"
            )
            fetched_foreign_owners.add(s_owner)
        pending_sector_items.append((s_unit, s_owner, s_tracking))

    if fetched_foreign_owners:
        foreign_rows: list[dict[str, Any]] = []
        for owner_uid in sorted(fetched_foreign_owners):
            foreign_rows.extend(owner_rows_by_uid.get(owner_uid, []))
        if foreign_rows:
            await enrich_automations_with_delivery_summary(foreign_rows)

    for entry, company_rows, tracking in deferred_company_summaries:
        last_run_at, last_result, next_run_at = _summarize_company_runs(company_rows)
        if next_run_at is None:
            task_nexts = [
                str(t["next_run_at"])
                for t in (tracking.get("tasks") or [])
                if isinstance(t, dict) and t.get("status") == "active" and t.get("next_run_at")
            ]
            if task_nexts:
                next_run_at = min(task_nexts)
        entry["last_run_at"] = last_run_at
        entry["last_result"] = last_result
        entry["next_run_at"] = next_run_at

    sector_jobs: list[dict[str, Any]] = [
        _build_sector_job_entry(
            uid, s_unit, owner_rows_by_uid.get(s_owner, []), s_tracking
        )
        for s_unit, s_owner, s_tracking in pending_sector_items
    ]

    from src.dalton.capabilities import CapabilityId, has_capability

    ops_jobs = await _fetch_ops_jobs()

    data_jobs_enabled = has_capability(CapabilityId.DATA_JOBS)
    data_jobs: list[dict[str, Any]] = []
    if is_internal and data_jobs_enabled:
        data_jobs = await _fetch_data_system_jobs()

    all_jobs = [*company_jobs, *sector_jobs, *home_jobs, *ops_jobs, *data_jobs]
    groups: dict[str, list[dict[str, Any]]] = {
        "company": company_jobs,
        "home": home_jobs,
        "host": [],
        "ops": ops_jobs,
    }
    if sector_jobs:
        groups["sector"] = sector_jobs
    if is_internal and data_jobs_enabled:
        groups["data"] = data_jobs
    payload: dict[str, Any] = {
        "ok": True,
        "is_pm": pm,
        "jobs": all_jobs,
        "groups": groups,
    }
    if units_unavailable:
        payload["units_unavailable"] = True
    return payload


async def _resolve_company_workspace_id(user_id: str, target: str) -> str:
    """Resolve a ticker or workspace_id string into a workspace_id for ``user_id``."""
    from src.dalton.autonomy.tracking import resolve_workspace_id_by_ticker_any_owner

    cleaned = str(target or "").strip()
    if "-" in cleaned and len(cleaned) >= 32:
        return cleaned
    resolved = await resolve_workspace_id_by_ticker(cleaned.upper(), user_id)
    if resolved:
        return resolved
    if is_pm_user(user_id):
        any_resolved = await resolve_workspace_id_by_ticker_any_owner(
            cleaned.upper(), user_id
        )
        if any_resolved:
            return any_resolved
    return cleaned


async def get_system_job_status(
    user_id: str,
    key: str,
    *,
    viewer_user_id: str | None = None,
) -> dict[str, Any]:
    """Return the status item for a single system job ``key``."""
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("user_id is required")
    effective_viewer = (
        str(viewer_user_id).strip()
        if viewer_user_id is not None and str(viewer_user_id).strip()
        else (_SYSTEM_JOB_VIEWER_USER_ID.get() or uid)
    )

    pm = is_pm_user(uid)
    scope, target = classify_system_job_key(key)
    if scope == "data":
        from src.dalton.capabilities import CapabilityId, has_capability

        if not has_capability(CapabilityId.DATA_JOBS):
            raise ValueError(f"数据任务能力未启用: {key}")
        if await get_user_tier(uid) not in ("admin", "internal"):
            raise PermissionError("仅内部成员可查看公司公共数据任务")
        job = await _fetch_single_data_system_job(target)
        return {"ok": True, "job": job}

    if scope == "ops":
        ops_jobs = await _fetch_ops_jobs()
        for item in ops_jobs:
            if item["key"] == target:
                return {"ok": True, "job": item}
        raise ValueError(f"未找到运维任务: {key}")

    rows = await list_all_user_automations(uid, name_prefix="dalton-")
    from src.dalton.services.execution_delivery_status import (
        enrich_automations_with_delivery_summary,
    )

    await enrich_automations_with_delivery_summary(rows)
    if scope == "home":
        specs = build_global_director_specs()
        by_name = {
            str(r.get("name") or "").strip(): r
            for r in rows
            if isinstance(r, dict) and r.get("name")
        }
        spec = next((s for s in specs if str(s["name"]) == target), None)
        if not spec:
            raise ValueError(f"未找到全局任务: {key}")
        job = _apply_caller_visibility(_build_home_job_entry(spec, by_name.get(target)), is_pm=pm)
        return {"ok": True, "job": job}

    from src.dalton.sharing import require_workspace_access

    if scope == "sector":
        s_unit = await _resolve_sector_unit_for_key(
            uid, target, include_all_for_pm=True
        )
        s_ws = str(s_unit.get("workspace_id") or "").strip()
        try:
            s_ws_row = await require_workspace_access(
                s_ws, effective_viewer, channel="web", need="read"
            )
        except HTTPException as exc:
            raise ValueError(f"未找到行业自动跟踪任务: {key}") from exc
        s_owner = (
            str(
                s_unit.get("lead_analyst_user_id")
                or s_unit.get("owner_user_id")
                or ""
            ).strip()
            or str(
                s_ws_row.get("user_id") if isinstance(s_ws_row, dict) else ""
            ).strip()
            or uid
        )
        s_tracking = await get_tracking_status(
            s_owner,
            s_ws,
            viewer_user_id=effective_viewer,
        )
        if str(s_tracking.get("subject_kind") or "") != "sector":
            raise ValueError(f"未找到行业自动跟踪任务: {key}")
        if s_owner == uid:
            sector_rows = rows
        else:
            sector_rows = await list_all_user_automations(
                s_owner, name_prefix="dalton-"
            )
            await enrich_automations_with_delivery_summary(sector_rows)
        return {
            "ok": True,
            "job": _build_sector_job_entry(
                effective_viewer, s_unit, sector_rows, s_tracking
            ),
        }

    ws_id = await _resolve_company_workspace_id(uid, target)
    if is_coverage_units_enabled() and (
        viewer_user_id is not None or _SYSTEM_JOB_VIEWER_USER_ID.get() is not None
    ):
        try:
            await require_workspace_access(
                ws_id, effective_viewer, channel="web", need="read"
            )
        except HTTPException as exc:
            raise ValueError(f"未找到公司自动跟踪任务: {key}") from exc
    entry = await _build_company_job_entry(
        uid,
        ws_id,
        rows,
        allow_registry_fallback=False,
        viewer_user_id=effective_viewer,
    )
    if not entry or not entry.get("ticker"):
        raise ValueError(f"未找到公司自动跟踪任务: {key}")
    return {"ok": True, "job": entry}


async def _enable_single_home_job(
    user_id: str,
    spec: dict[str, Any],
    existing_row: dict[str, Any] | None,
    *,
    force: bool = True,
    respect_user_pause: bool = False,
    actor_user_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    if existing_row and not force and respect_user_pause:
        r_meta = existing_row.get("metadata") if isinstance(existing_row.get("metadata"), dict) else {}
        if bool(r_meta.get("paused_by_user")):
            return None

    spec_copy = dict(spec)
    spec_meta = dict(spec_copy.get("metadata") or {})
    spec_meta["paused_by_user"] = None
    spec_copy["metadata"] = spec_meta
    spec_copy["status"] = "active"
    outer_ctx = get_current_history_context()
    effective_actor = (
        str(actor_user_id).strip()
        if actor_user_id is not None and str(actor_user_id).strip()
        else (
            str(outer_ctx.actor_user_id).strip()
            if outer_ctx is not None
            and outer_ctx.has_explicit_actor
            and outer_ctx.actor_user_id
            else user_id
        )
    )
    was_paused = bool(
        existing_row
        and str(existing_row.get("status") or "").strip().lower() == "paused"
    )
    with automation_history_context(
        actor_user_id=effective_actor,
        action="resume" if was_paused else "update",
        skip_if_unchanged=True,
    ):
        res = await schedule_dalton_automation_helper(
            str(spec_copy["name"]),
            spec_copy,
            user_id=user_id,
            workspace_id="home",
            role="chief_of_staff",
            action="upsert",
            conn=conn,
        )
    if isinstance(res, dict) and res.get("ok") is False:
        return res
    return None


async def _disable_single_home_job(
    user_id: str,
    spec: dict[str, Any],
    existing_row: dict[str, Any] | None,
    *,
    actor_user_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    conn_kw = {"conn": conn} if conn is not None else {}
    outer_ctx = get_current_history_context()
    effective_actor = (
        str(actor_user_id).strip()
        if actor_user_id is not None and str(actor_user_id).strip()
        else (
            str(outer_ctx.actor_user_id).strip()
            if outer_ctx is not None
            and outer_ctx.has_explicit_actor
            and outer_ctx.actor_user_id
            else user_id
        )
    )
    if existing_row and existing_row.get("automation_id"):
        new_meta = dict(existing_row.get("metadata") or {})
        new_meta["paused_by_user"] = True
        with automation_history_context(
            actor_user_id=effective_actor,
            action="pause",
            skip_if_unchanged=True,
        ):
            await auto_db.update_automation(
                str(existing_row["automation_id"]),
                user_id,
                status="paused",
                next_run_at=None,
                metadata=new_meta,
                **conn_kw,
            )
        return None

    # Create directly in paused state with paused_by_user=True so user choice is persisted
    spec_copy = dict(spec)
    spec_meta = dict(spec_copy.get("metadata") or {})
    spec_meta["paused_by_user"] = True
    spec_copy["metadata"] = spec_meta
    spec_copy["status"] = "paused"
    with automation_history_context(
        actor_user_id=effective_actor,
        action="create",
        skip_if_unchanged=True,
    ):
        res = await schedule_dalton_automation_helper(
            str(spec_copy["name"]),
            spec_copy,
            user_id=user_id,
            workspace_id="home",
            role="chief_of_staff",
            action="upsert",
            conn=conn,
        )
    if isinstance(res, dict) and res.get("ok") is False:
        return res
    return None


async def _create_paused_home_job_for_run_now(
    user_id: str,
    spec: dict[str, Any],
    *,
    actor_user_id: str | None = None,
    conn: Any = None,
) -> None:
    """Create a missing Home automation directly in ``paused`` state without ``paused_by_user``."""
    spec_copy = dict(spec)
    spec_meta = dict(spec_copy.get("metadata") or {})
    spec_meta.pop("paused_by_user", None)
    spec_copy["metadata"] = spec_meta
    spec_copy["status"] = "paused"
    outer_ctx = get_current_history_context()
    effective_actor = (
        str(actor_user_id).strip()
        if actor_user_id is not None and str(actor_user_id).strip()
        else (
            str(outer_ctx.actor_user_id).strip()
            if outer_ctx is not None
            and outer_ctx.has_explicit_actor
            and outer_ctx.actor_user_id
            else user_id
        )
    )
    with automation_history_context(
        actor_user_id=effective_actor,
        action="create",
        skip_if_unchanged=True,
    ):
        await schedule_dalton_automation_helper(
            str(spec_copy["name"]),
            spec_copy,
            user_id=user_id,
            workspace_id="home",
            role="chief_of_staff",
            action="upsert",
            conn=conn,
        )


async def _assert_unit_lead_for_managed_action(
    workspace_id: str,
    task_owner_user_id: str,
    actor_user_id: str,
) -> None:
    """Enforce C2 single-lead ownership on managed unit tracking toggles and run_now."""
    if not is_coverage_units_enabled():
        return
    from src.dalton.database.coverage_units import get_active_unit_by_workspace

    unit = await get_active_unit_by_workspace(str(workspace_id))
    if unit is None:
        return
    lead_uid = str(
        unit.get("lead_analyst_user_id") or unit.get("owner_user_id") or ""
    ).strip()
    if lead_uid and str(task_owner_user_id or "").strip() != lead_uid:
        raise PermissionError(
            f"工作区 {workspace_id} 已绑定覆盖单元，受管自动任务仅归属于当前主分析师（{lead_uid}）"
        )
    eff_actor = str(actor_user_id or task_owner_user_id or "").strip()
    if lead_uid and eff_actor != lead_uid and not is_pm_user(eff_actor):
        raise PermissionError(
            f"工作区 {workspace_id} 的受管自动任务仅当前主分析师（{lead_uid}）或 PM 可操作"
        )


async def toggle_system_job(
    user_id: str,
    key: str,
    enabled: bool | None = None,
    *,
    notify_routes: list[str] | None = None,
    cron_expr: str | None = None,
    timezone: str | None = None,
    actor_user_id: str | None = None,
    viewer_user_id: str | None = None,
    force: bool = True,
    respect_user_pause: bool = False,
) -> dict[str, Any]:
    """Enable (upsert/resume), disable (pause with ``paused_by_user``), or update schedule/routes of a system job."""
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("user_id is required")
    effective_viewer = (
        str(viewer_user_id).strip()
        if viewer_user_id is not None and str(viewer_user_id).strip()
        else (
            _SYSTEM_JOB_VIEWER_USER_ID.get()
            or (
                str(actor_user_id).strip()
                if actor_user_id is not None and str(actor_user_id).strip()
                else uid
            )
        )
    )

    scope, target = classify_system_job_key(key)
    if scope == "ops":
        raise PermissionError("运维任务为只读，不支持在系统内开关")

    if scope == "data":
        from src.dalton.capabilities import CapabilityId, has_capability

        if not has_capability(CapabilityId.DATA_JOBS):
            raise PermissionError("数据任务能力未启用")
        actor_uid = str(actor_user_id if actor_user_id is not None else uid).strip()
        if not actor_uid or await get_user_tier(actor_uid) not in ("admin", "internal"):
            raise PermissionError("仅内部成员可操作公司公共数据任务")
        if (
            enabled is None
            and notify_routes is None
            and cron_expr is None
            and timezone is None
        ):
            raise ValueError(
                "请至少提供 enabled、notify_routes、cron_expr 或 timezone"
            )
        if notify_routes is not None and not isinstance(notify_routes, list):
            raise ValueError("notify_routes 必须为字符串列表")
        cleaned_cron = (
            _validate_data_task_cron_expr(cron_expr)
            if cron_expr is not None
            else None
        )
        cleaned_tz = (
            _validate_data_task_timezone(timezone)
            if timezone is not None
            else None
        )
        from src.dalton.access_tiers import get_primary_admin_user_id

        pm_user_id = await get_primary_admin_user_id()
        if not pm_user_id:
            raise RuntimeError("未配置主管理员，无法操作数据任务")
        manifest_entry = _get_data_tasks_manifest_map()[target]
        now_iso = datetime.now(UTC).isoformat()
        route_key = f"data:{target}"
        submitted_route_map = (
            {route_key: list(notify_routes)} if notify_routes is not None else None
        )

        async def _read_unlocked_pm_routes() -> Mapping[str, Any] | None:
            unlocked = await get_user_preferences(pm_user_id)
            unlocked_mp = (
                (unlocked or {}).get("model_preference")
                if isinstance(unlocked, Mapping)
                else None
            )
            routes = (
                unlocked_mp.get(DALTON_NOTIFY_ROUTES_KEY)
                if isinstance(unlocked_mp, Mapping)
                else None
            )
            return routes if isinstance(routes, Mapping) else None

        async def _run_data_toggle_in_lock(
            prefetched_groups: Any,
            expected_stored_routes: dict[str, list[str]] | None,
        ) -> tuple[bool, list[str], int, dict[str, Any], list[str] | None]:
            normalized_routes_local: list[str] | None = None
            async with get_db_connection() as conn, conn.transaction():
                locked_prefs = await lock_user_preferences(pm_user_id, conn=conn)
                locked_model_pref = (
                    dict(locked_prefs.get("model_preference") or {})
                    if isinstance(locked_prefs, Mapping)
                    and isinstance(locked_prefs.get("model_preference"), Mapping)
                    else {}
                )
                stored_routes_raw = (
                    locked_model_pref.get(DALTON_NOTIFY_ROUTES_KEY)
                    if isinstance(
                        locked_model_pref.get(DALTON_NOTIFY_ROUTES_KEY), Mapping
                    )
                    else {}
                )
                if notify_routes is not None:
                    stored_route_entries = (
                        stored_routes_raw.get(route_key)
                        if isinstance(stored_routes_raw, Mapping)
                        else None
                    )
                    bound_dm_targets = await _validate_data_task_weixin_route_change(
                        actor_uid=actor_uid,
                        pm_user_id=pm_user_id,
                        old_routes=(
                            stored_route_entries
                            if isinstance(stored_route_entries, list)
                            else []
                        ),
                        new_routes=notify_routes,
                        conn=conn,
                    )
                    patch_model_pref: dict[str, Any] = {
                        DALTON_NOTIFY_ROUTES_KEY: {route_key: list(notify_routes)}
                    }
                    try:
                        validate_dalton_model_preferences(
                            patch_model_pref,
                            effective_model_preference={
                                **locked_model_pref,
                                **patch_model_pref,
                            },
                            stored_model_preference=locked_model_pref,
                            bound_dm_targets=bound_dm_targets,
                        )
                    except TuningError as exc:
                        raise ValueError(str(exc)) from exc
                    await validate_dalton_notify_routes_for_user(
                        actor_uid,
                        {route_key: list(notify_routes)},
                        stored_routes_raw,
                        discovered_groups=prefetched_groups,
                        expected_stored_routes=expected_stored_routes,
                    )
                    normalized_routes_local = list(
                        (patch_model_pref.get(DALTON_NOTIFY_ROUTES_KEY) or {}).get(
                            route_key
                        )
                        or []
                    )

                async with conn.cursor(row_factory=dict_row) as cur:
                    def_row = await _ensure_and_lock_data_task_def_row(
                        cur, manifest_entry
                    )
                    if def_row.get("deleted_at") is not None:
                        raise_not_found("Automation")
                    old_ver = int(def_row.get("config_version") or 1)
                    active_ver = int(def_row.get("active_version") or 1)
                    old_enabled = bool(def_row.get("enabled", False))
                    old_cron = str(
                        def_row.get("cron_expr") or manifest_entry.cron_expr
                    ).strip()
                    old_tz = str(
                        def_row.get("timezone") or manifest_entry.timezone
                    ).strip()
                    history = _parse_audit_history(def_row.get("audit_history"))
                    if not history:
                        history = _default_seed_audit_history(
                            enabled=old_enabled,
                            cron_expr=old_cron,
                            timezone=old_tz,
                        )

                    stored_routes_map = _extract_data_routes_from_model_pref(
                        locked_model_pref
                    )
                    active_entry = _find_audit_entry(history, active_ver)
                    active_snap = (active_entry or {}).get("snapshot")
                    if target in stored_routes_map:
                        old_routes = stored_routes_map[target]
                    elif isinstance(active_snap, Mapping) and isinstance(
                        active_snap.get("notify_routes"), list
                    ):
                        old_routes = [
                            str(x).strip()
                            for x in active_snap["notify_routes"]
                            if isinstance(x, str) and str(x).strip()
                        ]
                    else:
                        old_routes = []
                    # No stored data:<job> route and no explicit list in the active snapshot means the
                    # job inherits data_task/default routes; keep that as None in the new snapshot.
                    routes_inherited = (
                        target not in stored_routes_map
                        and normalized_routes_local is None
                        and not (
                            isinstance(active_snap, Mapping)
                            and isinstance(active_snap.get("notify_routes"), list)
                        )
                    )

                    new_enabled = (
                        bool(enabled) if enabled is not None else old_enabled
                    )
                    await _reject_enable_if_trial_run_active(
                        cur,
                        target,
                        current_enabled=old_enabled,
                        target_enabled=new_enabled,
                    )
                    new_routes = (
                        list(normalized_routes_local)
                        if normalized_routes_local is not None
                        else list(old_routes)
                    )
                    new_cron = (
                        cleaned_cron if cleaned_cron is not None else old_cron
                    )
                    new_tz = cleaned_tz if cleaned_tz is not None else old_tz

                    changes: dict[str, Any] = {}
                    if enabled is not None or new_enabled != old_enabled:
                        changes["enabled"] = {
                            "old": old_enabled,
                            "new": new_enabled,
                        }
                    if normalized_routes_local is not None or new_routes != old_routes:
                        changes["notify_routes"] = {
                            "old": old_routes,
                            "new": new_routes,
                        }
                    if cleaned_cron is not None or new_cron != old_cron:
                        changes["cron_expr"] = {
                            "old": old_cron,
                            "new": new_cron,
                        }
                    if cleaned_tz is not None or new_tz != old_tz:
                        changes["timezone"] = {
                            "old": old_tz,
                            "new": new_tz,
                        }

                    new_ver = old_ver + 1
                    audit_entry = {
                        "version": new_ver,
                        "prev_version": active_ver,
                        "actor_user_id": actor_uid,
                        "changed_at": now_iso,
                        "action": "update",
                        "changes": changes,
                        "snapshot": {
                            "enabled": new_enabled,
                            "notify_routes": None if routes_inherited else new_routes,
                            "cron_expr": new_cron,
                            "timezone": new_tz,
                        },
                    }
                    updated_history = history + [audit_entry]

                    await cur.execute(
                        """
                        UPDATE dalton_data_task_defs
                        SET
                            enabled = %s,
                            paused_by_user = %s,
                            cron_expr = %s,
                            timezone = %s,
                            config_version = %s,
                            active_version = %s,
                            updated_by = %s,
                            audit_history = %s,
                            updated_at = NOW()
                        WHERE job_key = %s
                        """,
                        (
                            new_enabled,
                            not new_enabled,
                            new_cron,
                            new_tz,
                            new_ver,
                            new_ver,
                            actor_uid,
                            Jsonb(updated_history),
                            target,
                        ),
                    )

                    if not new_enabled:
                        await cur.execute(
                            """
                            UPDATE dalton_data_task_runs
                            SET status = 'cancelled', updated_at = NOW()
                            WHERE job_key = %s AND status = 'queued'
                            """,
                            (target,),
                        )

                if normalized_routes_local is not None:
                    await _write_pm_data_task_notify_route_in_tx(
                        conn,
                        pm_user_id=pm_user_id,
                        job_key=target,
                        notify_routes=new_routes,
                    )

                job_entry = await _fetch_single_data_system_job(
                    target,
                    conn=conn,
                    pm_routes_override=new_routes,
                )
                return (
                    new_enabled,
                    new_routes,
                    new_ver,
                    job_entry,
                    normalized_routes_local,
                )

        new_enabled, new_routes, new_ver, job_entry, normalized_routes = (
            await run_with_feishu_group_prefetch(
                user_id=actor_uid,
                submitted_routes=submitted_route_map,
                read_unlocked_routes=_read_unlocked_pm_routes,
                run_in_lock=_run_data_toggle_in_lock,
            )
        )
        if normalized_routes is not None:
            await invalidate_user_prefs_cache(pm_user_id)
        return {
            "ok": True,
            "key": f"data:{target}",
            "enabled": new_enabled,
            "notify_routes": new_routes,
            "schedule": job_entry.get("schedule"),
            "timezone": job_entry.get("timezone"),
            "config_version": new_ver,
            "active_version": new_ver,
            "job": job_entry,
        }

    if (
        notify_routes is not None
        or cron_expr is not None
        or timezone is not None
    ):
        raise ValueError(
            "仅公司公共数据任务支持通过此接口修改 notify_routes、cron_expr 或 timezone"
        )
    if enabled is None:
        raise ValueError("enabled 不能为空")

    if scope == "home" and target != "dalton-earnings-calendar":
        require_pm_user(uid)

    outer_ctx = get_current_history_context()
    actor_uid = (
        str(actor_user_id).strip()
        if actor_user_id is not None and str(actor_user_id).strip()
        else (
            str(outer_ctx.actor_user_id).strip()
            if outer_ctx is not None
            and outer_ctx.has_explicit_actor
            and outer_ctx.actor_user_id
            else uid
        )
    )

    if scope == "home":
        specs = build_global_director_specs()
        spec = next((s for s in specs if str(s["name"]) == target), None)
        if not spec:
            raise ValueError(f"未找到全局任务: {key}")

        home_row: dict[str, Any] | None = None
        async with user_automations_lock(uid) as conn:
            rows = await list_all_user_automations(
                uid,
                name_prefix=target,
                conn=conn,
            )
            existing_row = next(
                (r for r in rows if isinstance(r, dict) and str(r.get("name") or "").strip() == target),
                None,
            )
            paused_by_user = bool(
                existing_row
                and isinstance(existing_row.get("metadata"), dict)
                and existing_row["metadata"].get("paused_by_user")
            )
            if enabled and not force and respect_user_pause and paused_by_user:
                home_row = existing_row
            else:
                with automation_history_context(
                    actor_user_id=actor_uid,
                    skip_if_unchanged=True,
                ):
                    if enabled:
                        op_res = await _enable_single_home_job(
                            uid,
                            spec,
                            existing_row,
                            force=force,
                            respect_user_pause=respect_user_pause,
                            conn=conn,
                        )
                    else:
                        op_res = await _disable_single_home_job(
                            uid,
                            spec,
                            existing_row,
                            conn=conn,
                        )
                if isinstance(op_res, dict) and op_res.get("ok") is False:
                    return op_res
                updated_rows = await list_all_user_automations(
                    uid,
                    name_prefix=target,
                    conn=conn,
                )
                home_row = next(
                    (r for r in updated_rows if isinstance(r, dict) and str(r.get("name") or "").strip() == target),
                    None,
                )
        if home_row is not None:
            from src.dalton.services.execution_delivery_status import (
                enrich_automations_with_delivery_summary,
            )

            await enrich_automations_with_delivery_summary([home_row])
        return {"ok": True, "job": _build_home_job_entry(spec, home_row)}

    if scope == "sector":
        s_unit = await _resolve_sector_unit_for_key(
            uid, target, include_all_for_pm=True
        )
        s_ws = str(s_unit.get("workspace_id"))
        await _assert_unit_lead_for_managed_action(s_ws, uid, effective_viewer)
        with automation_history_context(
            actor_user_id=actor_uid,
            skip_if_unchanged=True,
        ):
            if enabled:
                await enable_tracking(
                    uid,
                    s_ws,
                    force=force,
                    respect_user_pause=respect_user_pause,
                    viewer_user_id=effective_viewer,
                )
            else:
                await disable_tracking(
                    uid,
                    s_ws,
                    viewer_user_id=effective_viewer,
                )
        rows_after = await list_all_user_automations(uid, name_prefix="dalton-")
        from src.dalton.services.execution_delivery_status import (
            enrich_automations_with_delivery_summary,
        )

        await enrich_automations_with_delivery_summary(rows_after)
        s_tracking = await get_tracking_status(
            uid,
            s_ws,
            viewer_user_id=effective_viewer,
        )
        if str(s_tracking.get("subject_kind") or "") != "sector":
            raise ValueError(f"未找到行业自动跟踪任务: {key}")
        return {"ok": True, "job": _build_sector_job_entry(effective_viewer, s_unit, rows_after, s_tracking)}

    ws_id = await _resolve_company_workspace_id(uid, target)
    await _assert_unit_lead_for_managed_action(ws_id, uid, effective_viewer)
    with automation_history_context(
        actor_user_id=actor_uid,
        skip_if_unchanged=True,
    ):
        if enabled:
            await enable_tracking(
                uid,
                ws_id,
                force=force,
                respect_user_pause=respect_user_pause,
                viewer_user_id=effective_viewer,
            )
        else:
            await disable_tracking(
                uid,
                ws_id,
                viewer_user_id=effective_viewer,
            )
    rows_after = await list_all_user_automations(uid, name_prefix="dalton-")
    from src.dalton.services.execution_delivery_status import (
        enrich_automations_with_delivery_summary,
    )

    await enrich_automations_with_delivery_summary(rows_after)
    entry = await _build_company_job_entry(
        uid,
        ws_id,
        rows_after,
        viewer_user_id=effective_viewer,
    )
    if not entry:
        raise ValueError(f"未找到公司自动跟踪任务: {key}")
    return {"ok": True, "job": entry}


async def _trigger_automation_row_async(user_id: str, automation_row: dict[str, Any]) -> dict[str, Any]:
    """Trigger an automation row immediately via ``AutomationScheduler`` without altering its schedule."""
    auto_id = str(automation_row["automation_id"])
    # DALTON-HOOK(company-automations): a soft-deleted row is not triggered, including the not-found fallback
    from src.dalton.database.automation_recycle import automation_is_soft_deleted

    if automation_row.get("deleted_at") is not None or await automation_is_soft_deleted(auto_id):
        raise ValueError("Automation not found")
    try:
        res = await auto_lifecycle.trigger_automation(auto_id, user_id)
        return {
            "execution_id": res.get("execution_id"),
            "automation_id": auto_id,
            "status": "triggered",
        }
    except ValueError as exc:
        if "Automation not found" not in str(exc):
            raise
        logger.warning("[DALTON_SYSTEM_JOBS] trigger_automation fallback for %s: %s", auto_id, exc)
        scheduler = AutomationScheduler.get_instance()
        execution_id, parent = await exec_db.create_execution_for_live_parent(
            auto_id,
            user_id,
            datetime.now(UTC),
            scheduler.server_id,
        )
        scheduler.dispatch(parent, execution_id, name=f"manual_exec_{auto_id[:8]}")
        return {
            "execution_id": execution_id,
            "automation_id": auto_id,
            "status": "triggered",
        }


async def run_system_job_now(
    user_id: str,
    key: str,
    *,
    actor_user_id: str | None = None,
) -> dict[str, Any]:
    """Trigger an immediate asynchronous execution of a system job."""
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("user_id is required")

    scope, target = classify_system_job_key(key)
    if scope == "ops":
        raise PermissionError("运维任务为只读，不支持立即运行")

    if scope == "data":
        from src.dalton.capabilities import CapabilityId, has_capability

        if not has_capability(CapabilityId.DATA_JOBS):
            raise PermissionError("数据任务能力未启用")
        actor_uid = str(actor_user_id if actor_user_id is not None else uid).strip()
        if not actor_uid or await get_user_tier(actor_uid) not in ("admin", "internal"):
            raise PermissionError("仅内部成员可操作公司公共数据任务")
        from src.dalton.access_tiers import get_primary_admin_user_id

        primary_admin = await get_primary_admin_user_id()
        if not primary_admin:
            raise RuntimeError("未配置主管理员，无法操作数据任务")
        manifest_entry = _get_data_tasks_manifest_map()[target]
        now_utc = datetime.now(UTC)

        async with get_db_connection() as conn, conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT job_key, title, enabled, timeout_seconds, deleted_at
                    FROM dalton_data_task_defs
                    WHERE job_key = %s
                    FOR UPDATE
                    """,
                    (target,),
                )
                def_row = await cur.fetchone()
                if isinstance(def_row, Mapping) and def_row.get("deleted_at") is not None:
                    raise_not_found("Automation")
                if not isinstance(def_row, Mapping) or not bool(def_row.get("enabled", False)):
                    raise ValueError("任务已关闭，请先开启后再手动运行")

                timeout_s = max(60, int(def_row.get("timeout_seconds") or manifest_entry.timeout_seconds or 1800))
                deadline_utc = now_utc + timedelta(seconds=timeout_s)
                title = str(def_row.get("title") or manifest_entry.title)
                new_run_id = str(uuid4())

                await cur.execute(
                    """
                    INSERT INTO dalton_data_task_runs (
                        run_id,
                        job_key,
                        trigger_source,
                        triggered_by_user_id,
                        scheduled_slot_utc,
                        deadline_utc,
                        status
                    )
                    VALUES (%s::uuid, %s, 'manual', %s, %s, %s, 'queued')
                    ON CONFLICT (job_key) WHERE status = 'queued' DO NOTHING
                    RETURNING run_id
                    """,
                    (new_run_id, target, actor_uid, now_utc, deadline_utc),
                )
                inserted = await cur.fetchone()
                if isinstance(inserted, Mapping) and inserted.get("run_id"):
                    run_id = str(inserted["run_id"])
                    run_status = "queued"
                else:
                    await cur.execute(
                        """
                        SELECT run_id
                        FROM dalton_data_task_runs
                        WHERE job_key = %s AND status = 'queued'
                        ORDER BY created_at DESC
                        LIMIT 1
                        """,
                        (target,),
                    )
                    existing_queued = await cur.fetchone()
                    run_id = (
                        str(existing_queued["run_id"])
                        if isinstance(existing_queued, Mapping) and existing_queued.get("run_id")
                        else ""
                    )
                    run_status = "already_queued"

        where_hint = "设置 → 自动任务 → 数据任务面板"
        return {
            "ok": True,
            "key": f"data:{target}",
            "job_key": target,
            "scope": "data",
            "async": True,
            "status": run_status,
            "run_id": run_id,
            "triggered_by_user_id": actor_uid,
            "where_to_check": where_hint,
            "message": f"已将「{title}」加入执行队列（run_id={run_id}），将由后台调度器异步执行，可在「{where_hint}」查看结果。",
        }

    if scope == "home" and target != "dalton-earnings-calendar":
        require_pm_user(uid)

    if scope == "home":
        specs = build_global_director_specs()
        spec = next((s for s in specs if str(s["name"]) == target), None)
        if not spec:
            raise ValueError(f"未找到可立即运行的全局任务: {key}")

        async with user_automations_lock(uid) as conn:
            rows = await list_all_user_automations(
                uid,
                name_prefix=target,
                conn=conn,
            )
            row = next(
                (r for r in rows if isinstance(r, dict) and str(r.get("name") or "").strip() == target),
                None,
            )
            if row is None:
                # Create the row paused without paused_by_user so running once does not silently enable cron or mark user-paused
                actor_uid_home = str(actor_user_id if actor_user_id is not None else uid).strip() or uid
                with automation_history_context(
                    actor_user_id=actor_uid_home,
                    action="create",
                    skip_if_unchanged=True,
                ):
                    await _create_paused_home_job_for_run_now(uid, spec, conn=conn)
                rows = await list_all_user_automations(
                    uid,
                    name_prefix=target,
                    conn=conn,
                )
                row = next(
                    (r for r in rows if isinstance(r, dict) and str(r.get("name") or "").strip() == target),
                    None,
                )
        if row is None or not row.get("automation_id"):
            raise RuntimeError(f"无法准备全局任务实例: {target}")

        trig = await _trigger_automation_row_async(uid, row)
        title = HOME_JOB_TITLES.get(target, target)
        where_hint = (
            "设置 → 自动任务 / 数据源地图面板"
            if target == "dalton-data-health"
            else "设置 → 自动任务 或 Home 工作区对话记录"
        )
        return {
            "ok": True,
            "key": target,
            "scope": "home",
            "async": True,
            "status": "triggered",
            "automation_id": trig["automation_id"],
            "execution_id": trig["execution_id"],
            "where_to_check": where_hint,
            "message": f"已异步触发「{title}」（execution_id={trig['execution_id']}），请稍后在「{where_hint}」查看执行结果。",
        }

    # Sector scope: trigger the sector unit's agenda automation if it exists (P3)
    if scope == "sector":
        s_unit = await _resolve_sector_unit_for_key(
            uid, target, include_all_for_pm=True
        )
        s_slug = str(s_unit.get("slug") or "").strip()
        s_ws = str(s_unit.get("workspace_id"))
        eff_actor = str(
            actor_user_id
            if actor_user_id is not None
            else (_SYSTEM_JOB_VIEWER_USER_ID.get() or uid)
        ).strip()
        await _assert_unit_lead_for_managed_action(s_ws, uid, eff_actor)
        agenda_name = f"dalton-sector-{s_slug.lower()}-agenda"
        rows = await list_all_user_automations(uid, name_prefix=agenda_name)
        row = next(
            (
                r
                for r in rows
                if isinstance(r, dict)
                and str(r.get("name") or "").strip().lower() == agenda_name
                and str(r.get("user_id") or uid).strip() == uid
                and (not r.get("workspace_id") or str(r.get("workspace_id")) == str(s_ws))
            ),
            None,
        )
        if row is None or not row.get("automation_id"):
            raise ValueError("该行业未开启自动跟踪，请先开启")
        trig = await _trigger_automation_row_async(uid, row)
        s_name = str(s_unit.get("display_name") or s_slug)
        where_hint = f"{s_name} 行业工作区或「设置 → 自动任务」面板"
        return {
            "ok": True,
            "key": f"sector:{s_slug}",
            "scope": "sector",
            "async": True,
            "status": "triggered",
            "automation_id": trig["automation_id"],
            "execution_id": trig["execution_id"],
            "where_to_check": where_hint,
            "message": f"已异步触发 {s_name} 行业议程检查（execution_id={trig['execution_id']}），请稍后在{where_hint}查看运行结果。",
        }

    # Company scope: trigger the company's watch automation (`dalton-<t>-watch`) if it exists
    ws_id = await _resolve_company_workspace_id(uid, target)
    eff_actor = str(
        actor_user_id
        if actor_user_id is not None
        else (_SYSTEM_JOB_VIEWER_USER_ID.get() or uid)
    ).strip()
    await _assert_unit_lead_for_managed_action(ws_id, uid, eff_actor)
    tracking = await get_tracking_status(uid, ws_id, viewer_user_id=eff_actor or uid)
    ticker = str(tracking.get("ticker") or "").strip().upper()
    if tracking.get("status") == "not_applicable" or not ticker:
        raise ValueError(f"Unable to resolve company ticker for workspace '{ws_id}'")
    watch_name = f"dalton-{ticker.lower()}-watch"
    rows = await list_all_user_automations(uid, name_prefix=watch_name)
    row = next(
        (
            r
            for r in rows
            if isinstance(r, dict)
            and str(r.get("name") or "").strip().lower() == watch_name
            and str(r.get("user_id") or uid).strip() == uid
            and (not r.get("workspace_id") or str(r.get("workspace_id")) == str(ws_id))
        ),
        None,
    )
    if row is None or not row.get("automation_id"):
        raise ValueError("该公司未开启自动跟踪，请先开启")

    trig = await _trigger_automation_row_async(uid, row)
    where_hint = f"{ticker} 公司工作区或「设置 → 自动任务」面板"
    return {
        "ok": True,
        "key": f"company:{ticker}",
        "ticker": ticker,
        "workspace_id": ws_id,
        "scope": "company",
        "async": True,
        "status": "triggered",
        "automation_id": trig["automation_id"],
        "execution_id": trig["execution_id"],
        "where_to_check": where_hint,
        "message": f"已异步触发 {ticker} 自动盯盘检查（execution_id={trig['execution_id']}），请稍后在{where_hint}查看运行结果。",
    }
