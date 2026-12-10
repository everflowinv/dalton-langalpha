"""Unified execution guard for Dalton MCP gateway tool calls.

Enforces per-call:
- Scope verification via ``require_mcp_principal``
- Tiered Redis fixed-window rate limits and active-task concurrency caps
  (fail-closed on Redis outage for external accounts on ``task`` and ``paid``)
- 28-second coroutine timeout budget
- Structured ``CallToolResult(isError=True)`` business errors without leaking internals
- 24,000-character response size cap
- Non-blocking background audit logging to ``dalton_mcp_audit_logs``

Core-universal module (zero deployment-proprietary or single-vendor identifiers).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from uuid import UUID, uuid4

import pydantic_core
from fastapi import HTTPException
from mcp.types import CallToolResult, TextContent
from psycopg.rows import dict_row
from psycopg.types.json import Json
from redis.exceptions import RedisError

from src.dalton.access_tiers import get_user_tier, is_internal_tier
from src.dalton.mcp_gateway.server import (
    _current_caller_ip,
    current_mcp_grant_id,
    current_mcp_principal,
    require_mcp_principal,
)
from src.server.database import conversation as conv_db
from src.server.database.pool import get_db_connection
from src.server.database.runs import lifecycle as tl_db
from src.utils.cache.redis_cache import _RELEASE_LOCK_LUA, get_cache_client

logger = logging.getLogger(__name__)

ToolKind = Literal["read", "task", "data", "paid"]

TOOL_TIMEOUT_SECONDS: float = 28.0
MAX_RESPONSE_CHARS: int = 24_000
DEFAULT_SLICE_CHARS: int = 16_000
MAX_SLICE_CHARS: int = 20_000
MAX_ARGS_SUMMARY_BYTES: int = 1_024
_MAX_PENDING_AUDIT_TASKS: int = 256
_MINUTE_TTL_SECONDS: int = 120
_DAY_TTL_SECONDS: int = 90_000
_TASK_LOCK_TTL_SECONDS: int = 30
_TASK_LOCK_POLL_SECONDS: float = 0.05
_LOCK_RELEASE_TIMEOUT_SECONDS: float = 2.0

# Tiered default limits from DESIGN §6.3
_GLOBAL_PER_MINUTE: dict[str, int] = {"external": 45, "internal": 120}
_DATA_PER_MINUTE: dict[str, int] = {"external": 25, "internal": 60}
_DATA_PER_DAY: dict[str, int] = {"external": 300, "internal": 2000}
_PAID_PER_MINUTE: dict[str, int] = {"external": 10, "internal": 30}
_PAID_PER_DAY_DEFAULT: dict[str, int] = {"external": 30, "internal": 300}
_TASK_PER_DAY: dict[str, int] = {"external": 15, "internal": 100}
_TASK_MAX_CONCURRENT: dict[str, int] = {"external": 3, "internal": 5}  # user 12-03: external 3

_SECRET_KEY_RE = re.compile(
    r"(token|secret|password|passwd|authorization|api[_-]?key|cookie|credential)",
    re.IGNORECASE,
)
_SENSITIVE_TEXT_KEY_RE = re.compile(
    r"(^|_)(prompt|query|q|search|keyword|keywords|path|file_path|filepath|section|content|text|message|body|notes?)$",
    re.IGNORECASE,
)
_HEADING_RE = re.compile(r"^(#{2,3})\s+(.+?)\s*$", re.MULTILINE)

_AUDIT_TASKS: set[asyncio.Task[Any]] = set()


class McpToolError(Exception):
    """Structured business error surfaced as ``CallToolResult(isError=True)``."""

    def __init__(
        self,
        error: str,
        message: str,
        *,
        retryable: bool = False,
        retry_after_s: int | None = None,
        audit_status: str = "tool_error",
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.error = error
        self.message = message
        self.retryable = retryable
        self.retry_after_s = retry_after_s
        self.audit_status = audit_status
        self.extra = dict(extra) if extra else None


def make_tool_error(
    error: str,
    message: str,
    *,
    retryable: bool = False,
    retry_after_s: int | None = None,
    extra: dict[str, Any] | None = None,
) -> CallToolResult:
    """Build a structured ``CallToolResult(isError=True)`` payload."""
    payload: dict[str, Any] = {
        "error": error,
        "message": message,
        "retryable": retryable,
        "retry_after_s": retry_after_s,
    }
    if extra:
        for k, v in extra.items():
            if k not in payload:
                payload[k] = v
    text = json.dumps(payload, ensure_ascii=False)
    return CallToolResult(
        isError=True,
        content=[TextContent(type="text", text=text)],
        structuredContent=payload,
    )


def _external_paid_daily_limit() -> int:
    raw = os.getenv("DALTON_MCP_EXTERNAL_PAID_DOC_DAILY_LIMIT", "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return _PAID_PER_DAY_DEFAULT["external"]


def _limit_bucket(user_tier: str) -> Literal["external", "internal"]:
    return "internal" if is_internal_tier(user_tier) else "external"


def _seconds_until_next_minute(now_ts: float) -> int:
    return max(1, 60 - int(now_ts % 60))


def _seconds_until_utc_midnight(now_dt: datetime) -> int:
    tomorrow = (now_dt + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return max(1, int((tomorrow - now_dt).total_seconds()))


def _get_redis_client() -> Any | None:
    cache = get_cache_client()
    if (
        cache is None
        or not getattr(cache, "enabled", False)
        or getattr(cache, "client", None) is None
    ):
        return None
    return cache.client


async def _incr_window(redis_client: Any, key: str, ttl_seconds: int) -> int:
    count = int(await redis_client.incr(key))
    if count == 1:
        await redis_client.expire(key, ttl_seconds)
    return count


async def _open_automation_executions_of_user(user_id: str) -> list[dict[str, Any]]:
    """Return active (pending/running) automation executions not yet linked to an open run."""
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT e.automation_execution_id,
                       e.status,
                       e.conversation_response_id,
                       e.conversation_thread_id
                FROM automation_executions e
                JOIN automations a ON a.automation_id = e.automation_id
                WHERE a.user_id = %s
                  AND e.status IN ('pending', 'running')
                  AND NOT EXISTS (
                      SELECT 1 FROM conversation_responses r
                      WHERE r.user_id = a.user_id
                        AND r.status = 'in_progress'
                        AND (
                            (e.conversation_response_id IS NOT NULL
                             AND r.conversation_response_id = e.conversation_response_id)
                            OR r.metadata->>'automation_execution_id' = e.automation_execution_id::text
                            OR (e.status = 'running'
                                AND e.conversation_thread_id IS NOT NULL
                                AND r.conversation_thread_id = e.conversation_thread_id)
                        )
                  )
                """,
                (user_id,),
            )
            return [dict(r) for r in await cur.fetchall()]


async def _check_task_concurrency(
    *,
    user_id: str,
    user_tier: str,
) -> None:
    """Enforce active-task concurrency cap against Postgres run and automation ledgers."""
    bucket = _limit_bucket(user_tier)
    max_conc = _TASK_MAX_CONCURRENT[bucket]
    try:
        open_runs = await tl_db.open_runs_of_user(user_id)
        open_execs = await _open_automation_executions_of_user(user_id)
    except Exception as exc:
        logger.warning(
            "MCP task concurrency check failed for user_id=%s: %s",
            user_id,
            type(exc).__name__,
        )
        if bucket == "external":
            raise McpToolError(
                "service_unavailable",
                "无法校验当前并发任务数，请稍后重试。",
                retryable=True,
                retry_after_s=30,
                audit_status="rate_limited",
            ) from exc
        open_runs = []
        open_execs = []

    seen_run_ids: set[str] = set()
    seen_thread_ids: set[str] = set()
    seen_exec_ids: set[str] = set()
    for run in open_runs:
        if not isinstance(run, dict):
            continue
        rid = str(run.get("conversation_response_id") or "")
        if rid:
            seen_run_ids.add(rid)
        tid = str(run.get("conversation_thread_id") or "")
        if tid:
            seen_thread_ids.add(tid)
        meta = run.get("metadata")
        if isinstance(meta, dict) and meta.get("automation_execution_id"):
            seen_exec_ids.add(str(meta["automation_execution_id"]))

    extra_execs = 0
    for ex in open_execs:
        if not isinstance(ex, dict):
            extra_execs += 1
            continue
        status = str(ex.get("status") or "").strip().lower()
        if status and status not in ("pending", "running"):
            continue
        ex_id = str(ex.get("automation_execution_id") or "")
        if ex_id and ex_id in seen_exec_ids:
            continue
        ex_rid = str(ex.get("conversation_response_id") or "")
        if ex_rid and ex_rid in seen_run_ids:
            continue
        ex_tid = str(ex.get("conversation_thread_id") or "")
        if status == "running" and ex_tid and ex_tid in seen_thread_ids:
            continue
        if ex_id:
            seen_exec_ids.add(ex_id)
        extra_execs += 1

    if len(open_runs) + extra_execs >= max_conc:
        raise McpToolError(
            "rate_limited",
            f"当前并发运行中的后台任务已达上限（{max_conc} 个），请等待现有任务完成后再提交。",
            retryable=True,
            retry_after_s=30,
            audit_status="rate_limited",
        )


async def _consume_task_daily_quota(
    redis_client: Any,
    *,
    user_id: str,
    user_tier: str,
) -> None:
    """Increment and enforce the daily background task submission quota."""
    bucket = _limit_bucket(user_tier)
    now_dt = datetime.fromtimestamp(time.time(), tz=timezone.utc)
    day_str = now_dt.strftime("%Y%m%d")
    day_retry = _seconds_until_utc_midnight(now_dt)
    d_limit = _TASK_PER_DAY[bucket]
    try:
        d_count = await _incr_window(
            redis_client,
            f"dalton:mcp:quota:task:{user_id}:{day_str}",
            _DAY_TTL_SECONDS,
        )
    except Exception as exc:
        logger.warning(
            "MCP daily task quota Redis error (user_id=%s tier=%s): %s",
            user_id,
            user_tier,
            type(exc).__name__,
        )
        if bucket == "external":
            raise McpToolError(
                "rate_limit_unavailable",
                "限流服务暂不可用，请稍后重试。",
                retryable=True,
                retry_after_s=30,
                audit_status="rate_limited",
            ) from exc
        return
    if d_count > d_limit:
        raise McpToolError(
            "rate_limited",
            f"今日后台任务提交配额（{d_limit} 次/天）已用尽，请明日再试。",
            retryable=False,
            retry_after_s=day_retry,
            audit_status="rate_limited",
        )


_DETACHED_RELEASES: set[asyncio.Future[Any]] = set()


async def _release_with_deadline(
    coro: Awaitable[Any],
    *,
    timeout_s: float | None = None,
) -> None:
    """Run a Redis lock cleanup under a single absolute short deadline."""
    eff_timeout = _LOCK_RELEASE_TIMEOUT_SECONDS if timeout_s is None else timeout_s
    deadline = time.monotonic() + eff_timeout
    task = asyncio.ensure_future(coro)
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if not task.done():
                task.cancel()
            with contextlib.suppress(BaseException):
                await task
            return
        await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
    except asyncio.CancelledError:
        # The caller is being cancelled: let the shielded release finish on its own
        # (it is a short compare-and-delete) instead of awaiting inside a cancelled task.
        if not task.done():
            _DETACHED_RELEASES.add(task)
            task.add_done_callback(_DETACHED_RELEASES.discard)
        raise
    except BaseException:
        if not task.done():
            task.cancel()
        with contextlib.suppress(BaseException):
            await task


async def _release_redis_lock(
    redis_client: Any,
    key: str,
    token: str,
    *,
    cache: Any | None = None,
) -> None:
    """Release a Redis lock atomically (compare-and-delete) under a single short deadline."""
    release_fn = getattr(cache, "release_lock", None) if cache is not None else None
    eval_fn = getattr(redis_client, "eval", None)
    if not callable(release_fn) and not callable(eval_fn):
        logger.warning(
            "Skipping non-atomic Redis lock release for key=%s (no release_lock/eval)",
            key,
        )
        return

    async def _do_release() -> None:
        if callable(release_fn):
            await release_fn(key, token)
            return
        await eval_fn(_RELEASE_LOCK_LUA, 1, key, token)

    await _release_with_deadline(_do_release())


@contextlib.asynccontextmanager
async def task_dispatch_admission(
    *,
    user_id: str,
    user_tier: str,
) -> AsyncIterator[None]:
    """Serialize per-account task concurrency check, daily quota charge, and dispatch.

    Holds a short Redis ``SET NX`` lock (30s TTL) per ``user_id`` across the
    concurrency check and dispatch call, releasing it once dispatch returns.
    External accounts fail closed when Redis is unavailable.
    """
    bucket = _limit_bucket(user_tier)
    cache = get_cache_client()
    redis_client = _get_redis_client()
    if redis_client is None:
        if bucket == "external":
            raise McpToolError(
                "rate_limit_unavailable",
                "限流服务暂不可用，请稍后重试。",
                retryable=True,
                retry_after_s=30,
                audit_status="rate_limited",
            )
        logger.warning(
            "MCP task lock Redis unavailable (degraded allow): user_id=%s tier=%s",
            user_id,
            user_tier,
        )
        await _check_task_concurrency(user_id=user_id, user_tier=user_tier)
        yield
        return

    lock_key = f"dalton:mcp:task_lock:{user_id}"
    lock_token = f"lock:{uuid4().hex}"
    lock_acquired = False
    try:
        while True:
            acquired = await redis_client.set(
                lock_key,
                lock_token,
                nx=True,
                ex=_TASK_LOCK_TTL_SECONDS,
            )
            if acquired:
                lock_acquired = True
                break
            await asyncio.sleep(_TASK_LOCK_POLL_SECONDS)
    except TimeoutError:
        raise
    except (RedisError, OSError) as exc:
        logger.warning(
            "MCP task lock Redis error (user_id=%s tier=%s): %s",
            user_id,
            user_tier,
            type(exc).__name__,
        )
        if bucket == "external":
            raise McpToolError(
                "rate_limit_unavailable",
                "限流服务暂不可用，请稍后重试。",
                retryable=True,
                retry_after_s=30,
                audit_status="rate_limited",
            ) from exc

    try:
        await _check_task_concurrency(user_id=user_id, user_tier=user_tier)
        if lock_acquired:
            await _consume_task_daily_quota(
                redis_client,
                user_id=user_id,
                user_tier=user_tier,
            )
        yield
    finally:
        if lock_acquired:
            use_cache = cache if getattr(cache, "client", None) is redis_client else None
            await _release_redis_lock(
                redis_client, lock_key, lock_token, cache=use_cache
            )


async def _enforce_rate_limits_once(
    *,
    user_id: str,
    user_tier: str,
    kind: ToolKind,
    include_task_admission: bool = True,
) -> None:
    """Enforce tiered Redis fixed-window limits and active-task concurrency cap."""
    bucket = _limit_bucket(user_tier)
    now_ts = time.time()
    now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    epoch_min = int(now_ts // 60)
    day_str = now_dt.strftime("%Y%m%d")
    min_retry = _seconds_until_next_minute(now_ts)
    day_retry = _seconds_until_utc_midnight(now_dt)

    # Task concurrency check against Postgres run ledger before consuming Redis quota.
    if kind == "task" and include_task_admission:
        await _check_task_concurrency(user_id=user_id, user_tier=user_tier)

    redis_client = _get_redis_client()
    if redis_client is None:
        if bucket == "external" and kind in ("task", "paid"):
            raise McpToolError(
                "rate_limit_unavailable",
                "限流服务暂不可用，请稍后重试。",
                retryable=True,
                retry_after_s=30,
                audit_status="rate_limited",
            )
        logger.warning(
            "MCP rate limiter Redis unavailable (degraded allow): user_id=%s tier=%s kind=%s",
            user_id,
            user_tier,
            kind,
        )
        return

    try:
        # 1. Global per-minute limit across all MCP calls.
        all_limit = _GLOBAL_PER_MINUTE[bucket]
        all_count = await _incr_window(
            redis_client,
            f"dalton:mcp:rl:all:{user_id}:{epoch_min}",
            _MINUTE_TTL_SECONDS,
        )
        if all_count > all_limit:
            raise McpToolError(
                "rate_limited",
                f"请求过于频繁（上限 {all_limit} 次/分钟），请稍后再试。",
                retryable=True,
                retry_after_s=min_retry,
                audit_status="rate_limited",
                extra={"window": "minute"},
            )

        # 2. Kind-specific limits.
        if kind == "data":
            m_limit = _DATA_PER_MINUTE[bucket]
            m_count = await _incr_window(
                redis_client,
                f"dalton:mcp:rl:data:{user_id}:{epoch_min}",
                _MINUTE_TTL_SECONDS,
            )
            if m_count > m_limit:
                raise McpToolError(
                    "rate_limited",
                    f"数据查询频率已达上限（{m_limit} 次/分钟），请稍后再试。",
                    retryable=True,
                    retry_after_s=min_retry,
                    audit_status="rate_limited",
                    extra={"window": "minute"},
                )
            d_limit = _DATA_PER_DAY[bucket]
            d_count = await _incr_window(
                redis_client,
                f"dalton:mcp:quota:data:{user_id}:{day_str}",
                _DAY_TTL_SECONDS,
            )
            if d_count > d_limit:
                raise McpToolError(
                    "rate_limited",
                    f"今日数据查询配额（{d_limit} 次/天）已用尽，请明日再试。",
                    retryable=False,
                    retry_after_s=day_retry,
                    audit_status="rate_limited",
                )
        elif kind == "paid":
            m_limit = _PAID_PER_MINUTE[bucket]
            m_count = await _incr_window(
                redis_client,
                f"dalton:mcp:rl:paid:{user_id}:{epoch_min}",
                _MINUTE_TTL_SECONDS,
            )
            if m_count > m_limit:
                raise McpToolError(
                    "rate_limited",
                    f"付费研究全文读取频率已达上限（{m_limit} 次/分钟），请稍后再试。",
                    retryable=True,
                    retry_after_s=min_retry,
                    audit_status="rate_limited",
                    extra={"window": "minute"},
                )
            d_limit = (
                _external_paid_daily_limit()
                if bucket == "external"
                else _PAID_PER_DAY_DEFAULT["internal"]
            )
            d_count = await _incr_window(
                redis_client,
                f"dalton:mcp:quota:paid:{user_id}:{day_str}",
                _DAY_TTL_SECONDS,
            )
            if d_count > d_limit:
                raise McpToolError(
                    "rate_limited",
                    f"今日付费研究全文读取配额（{d_limit} 篇/天）已用尽，请明日再试或使用摘要检索。",
                    retryable=False,
                    retry_after_s=day_retry,
                    audit_status="rate_limited",
                )
        elif kind == "task" and include_task_admission:
            await _consume_task_daily_quota(
                redis_client,
                user_id=user_id,
                user_tier=user_tier,
            )
    except McpToolError:
        raise
    except Exception as exc:
        logger.warning(
            "MCP rate limiter Redis error (user_id=%s tier=%s kind=%s): %s",
            user_id,
            user_tier,
            kind,
            type(exc).__name__,
        )
        if bucket == "external" and kind in ("task", "paid"):
            raise McpToolError(
                "rate_limit_unavailable",
                "限流服务暂不可用，请稍后重试。",
                retryable=True,
                retry_after_s=30,
                audit_status="rate_limited",
            ) from exc



# A per-minute limit waits for the next window instead of failing, while the
# wait still fits in the tool's 28-second budget; daily quotas and the task
# concurrency cap answer at once (user decision 12-03).
_MINUTE_QUEUE_MAX_WAIT_S: float = 20.0


async def _enforce_rate_limits(
    *,
    user_id: str,
    user_tier: str,
    kind: ToolKind,
    include_task_admission: bool = True,
) -> None:
    for attempt in range(2):
        try:
            await _enforce_rate_limits_once(
                user_id=user_id,
                user_tier=user_tier,
                kind=kind,
                include_task_admission=include_task_admission,
            )
            return
        except McpToolError as exc:
            window = (exc.extra or {}).get("window")
            wait_s = float(exc.retry_after_s or 0)
            if attempt or window != "minute" or wait_s > _MINUTE_QUEUE_MAX_WAIT_S:
                raise
            await asyncio.sleep(wait_s + 0.2)

def hash_text_for_audit(value: str | None) -> dict[str, Any] | None:
    """Summarize sensitive text (prompt, search query, file path) as length + hash only."""
    if value is None:
        return None
    raw_bytes = value.encode("utf-8", errors="replace")
    return {
        "chars": len(value),
        "bytes": len(raw_bytes),
        "sha256": hashlib.sha256(raw_bytes).hexdigest()[:16],
    }


def sanitize_args_summary(args_summary: dict[str, Any] | None) -> dict[str, Any]:
    """Redact secret keys, hash sensitive/long strings, and bound serialized JSON to <= 1 KB."""
    if not isinstance(args_summary, dict):
        return {}

    def _clean_val(val: Any, *, force_hash_str: bool = False) -> Any:
        if val is None or isinstance(val, (bool, int, float)):
            return val
        if isinstance(val, str):
            raw_bytes = val.encode("utf-8", errors="replace")
            if force_hash_str or len(val) > 200 or len(raw_bytes) > 256:
                return hash_text_for_audit(val)
            return val
        if isinstance(val, (list, tuple)):
            return [_clean_val(item, force_hash_str=force_hash_str) for item in val[:10]]
        if isinstance(val, dict):
            nested: dict[str, Any] = {}
            for nk, nv in list(val.items())[:10]:
                ks = str(nk)
                if _SECRET_KEY_RE.search(ks):
                    nested[ks] = "[REDACTED]"
                else:
                    nested[ks] = _clean_val(
                        nv,
                        force_hash_str=force_hash_str or bool(_SENSITIVE_TEXT_KEY_RE.search(ks)),
                    )
            return nested
        text = str(val)
        return hash_text_for_audit(text) if force_hash_str else text[:120]

    cleaned: dict[str, Any] = {}
    for k, v in list(args_summary.items())[:20]:
        ks = str(k)
        if _SECRET_KEY_RE.search(ks):
            cleaned[ks] = "[REDACTED]"
        else:
            cleaned[ks] = _clean_val(
                v,
                force_hash_str=bool(_SENSITIVE_TEXT_KEY_RE.search(ks)),
            )

    encoded = json.dumps(cleaned, ensure_ascii=False, default=str).encode("utf-8")
    if len(encoded) <= MAX_ARGS_SUMMARY_BYTES:
        return cleaned

    # Iteratively drop keys from the end until serialized form fits <= 1 KB.
    trimmed: dict[str, Any] = {}
    for k, v in cleaned.items():
        candidate = {**trimmed, k: v}
        if (
            len(json.dumps(candidate, ensure_ascii=False, default=str).encode("utf-8"))
            > MAX_ARGS_SUMMARY_BYTES - 32
        ):
            trimmed["_truncated"] = True
            break
        trimmed[k] = v
    return trimmed


def slice_text(
    text: str,
    *,
    offset_chars: int = 0,
    max_chars: int = DEFAULT_SLICE_CHARS,
) -> dict[str, Any]:
    """Slice ``text`` cleanly by character offset and bounded window size."""
    safe_offset = max(0, int(offset_chars))
    safe_max = max(1, min(int(max_chars), MAX_SLICE_CHARS))
    total = len(text)
    if safe_offset >= total:
        return {
            "slice": "",
            "offset_chars": safe_offset,
            "next_offset_chars": None,
            "truncated": False,
            "total_chars": total,
        }
    end = min(total, safe_offset + safe_max)
    truncated = end < total
    return {
        "slice": text[safe_offset:end],
        "offset_chars": safe_offset,
        "next_offset_chars": end if truncated else None,
        "truncated": truncated,
        "total_chars": total,
    }


def extract_markdown_toc_and_section(
    text: str,
    section: str | None = None,
) -> tuple[list[str], str]:
    """Extract H2/H3 Markdown headings and optionally isolate one named section."""
    matches = list(_HEADING_RE.finditer(text))
    toc = [m.group(2).strip() for m in matches]
    if not section or not section.strip():
        return toc, text

    needle = section.strip().lower()
    chosen_idx: int | None = None
    for idx, m in enumerate(matches):
        if m.group(2).strip().lower() == needle:
            chosen_idx = idx
            break
    if chosen_idx is None:
        for idx, m in enumerate(matches):
            if needle in m.group(2).strip().lower():
                chosen_idx = idx
                break
    if chosen_idx is None:
        return toc, ""

    start_match = matches[chosen_idx]
    start_level = len(start_match.group(1))
    start_pos = start_match.start()
    end_pos = len(text)
    for next_match in matches[chosen_idx + 1 :]:
        if len(next_match.group(1)) <= start_level:
            end_pos = next_match.start()
            break
    return toc, text[start_pos:end_pos].strip()


_PRIMARY_BODY_FIELDS: tuple[str, ...] = (
    "content",
    "content_slice",
    "answer_slice",
    "text",
    "output_preview",
)
_PRIMARY_TEXT_FIELDS: tuple[str, ...] = (
    *_PRIMARY_BODY_FIELDS,
    "summary",
)
_AUXILIARY_LIST_FIELDS: tuple[str, ...] = (
    "toc",
    "available_sections",
)
_ISO_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_QUARTER_PERIOD_RE = re.compile(r"^\d{4}Q[1-4]$")
_SERIES_DATE_KEYS: tuple[str, ...] = (
    "observation_date",
    "record_date",
    "date",
    "timestamp",
    "datetime",
    "period_end",
    "end",
    "filed",
    "calendar_period",
)
_PRIORITY_LIST_FIELDS: tuple[str, ...] = (
    "rows",
    "hits",
    "results",
    "items",
    "filings",
    "quotes",
    "transcripts",
    "consensus_rows",
    "entries",
    "executions",
    "holdings",
    "watchlists",
    "deliverables",
    "maturities",
    "available_sections",
    "toc",
    "indices",
    "sectors",
)
_PRIORITY_DICT_FIELDS: tuple[str, ...] = (
    "concepts",
    "series",
    "snapshot",
    "metadata",
)
_PRESERVED_SCALAR_KEYS: frozenset[str] = frozenset(
    {
        "action",
        "status",
        "symbol",
        "id",
        "doc_id",
        "item_id",
        "source",
        "statement",
        "period",
        "currency",
        "view",
        "market",
        "series_id",
        "workspace_id",
        "path",
        "dalton_url",
        "url",
        "offset_chars",
        "next_offset_chars",
        "has_more",
        "truncated",
        "count",
    }
)


def _serialize_mcp_json(payload: Any) -> str:
    """Serialize ``payload`` identically to MCP SDK's unstructured TextContent block."""
    return pydantic_core.to_json(payload, fallback=str, indent=2).decode()


def _json_len(payload: Any) -> int:
    return len(_serialize_mcp_json(payload))


def _extract_item_date_key(item: Any, *, date_col_idx: int | None) -> str | None:
    if isinstance(item, dict):
        for dk in _SERIES_DATE_KEYS:
            val = item.get(dk)
            if isinstance(val, str):
                s = val.strip()
                if _ISO_DATE_PREFIX_RE.match(s) or _QUARTER_PERIOD_RE.match(s):
                    return s
        return None
    if isinstance(item, (list, tuple)) and item:
        idx = date_col_idx if date_col_idx is not None else 0
        if 0 <= idx < len(item) and isinstance(item[idx], str):
            s = item[idx].strip()
            if _ISO_DATE_PREFIX_RE.match(s) or _QUARTER_PERIOD_RE.match(s):
                return s
    return None


def _is_ascending_time_series(result: dict[str, Any], items: list[Any]) -> bool:
    if len(items) < 2:
        return False
    date_col_idx: int | None = None
    cols = result.get("columns")
    if isinstance(cols, list):
        for idx, col in enumerate(cols):
            if isinstance(col, str) and col.strip().lower() in _SERIES_DATE_KEYS:
                date_col_idx = idx
                break
    dates: list[str] = []
    for item in items:
        dk = _extract_item_date_key(item, date_col_idx=date_col_idx)
        if dk is None:
            return False
        dates.append(dk)
    return dates[0] < dates[-1] and all(a <= b for a, b in zip(dates, dates[1:]))


def _shrink_string_field_to_fit(
    result: dict[str, Any],
    key: str,
    *,
    update_offset: bool,
) -> int:
    val = result.get(key)
    if not isinstance(val, str) or not val:
        return _json_len(result)
    result["truncated"] = True
    has_offset = (
        update_offset
        and isinstance(result.get("offset_chars"), int)
        and not isinstance(result.get("offset_chars"), bool)
    )
    offset_base = int(result["offset_chars"]) if has_offset else 0

    def _apply(keep: int) -> int:
        result[key] = val[:keep]
        if has_offset:
            result["next_offset_chars"] = (offset_base + keep) if keep > 0 else None
        return _json_len(result)

    if _apply(0) > MAX_RESPONSE_CHARS:
        return _json_len(result)

    lo, hi = 0, len(val)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if _apply(mid) <= MAX_RESPONSE_CHARS:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return _apply(best)


def _compact_nested_item(value: Any, *, max_str: int = 256, max_list: int = 8) -> Any:
    if isinstance(value, str):
        return value[:max_str] if len(value) > max_str else value
    if isinstance(value, list):
        if max_list <= 0:
            sliced: list[Any] = []
        elif len(value) > max_list:
            sliced = (
                value[-max_list:]
                if _is_ascending_time_series({}, value)
                else value[:max_list]
            )
        else:
            sliced = value
        return [
            _compact_nested_item(el, max_str=max_str, max_list=max_list)
            for el in sliced
        ]
    if isinstance(value, dict):
        return {
            k: _compact_nested_item(v, max_str=max_str, max_list=max_list)
            for k, v in value.items()
        }
    return value


def _shrink_list_field_to_fit(result: dict[str, Any], key: str) -> int:
    orig = result.get(key)
    if not isinstance(orig, list) or not orig:
        return _json_len(result)
    orig_list = list(orig)
    sync_count = (
        isinstance(result.get("count"), int)
        and not isinstance(result.get("count"), bool)
        and result["count"] == len(orig_list)
    )
    keep_tail = _is_ascending_time_series(result, orig_list)
    result["truncated"] = True
    if "has_more" in result:
        result["has_more"] = True

    def _apply(keep: int) -> int:
        if keep <= 0:
            result[key] = []
        elif keep_tail:
            result[key] = orig_list[-keep:]
        else:
            result[key] = orig_list[:keep]
        if sync_count:
            result["count"] = keep
        return _json_len(result)

    # Binary search for the largest slice (tail for ascending time series, prefix otherwise) that fits.
    if _apply(0) <= MAX_RESPONSE_CHARS:
        lo, hi = 0, len(orig_list)
        best = 0
        while lo <= hi:
            mid = (lo + hi) // 2
            if _apply(mid) <= MAX_RESPONSE_CHARS:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        if best > 0:
            return _apply(best)
        # Even a single element exceeded the cap (e.g. overview dict): try compacting the most relevant item.
        fallback_item = orig_list[-1] if keep_tail else orig_list[0]
        compacted_item = _compact_nested_item(fallback_item)
        result[key] = [compacted_item]
        if sync_count:
            result["count"] = 1
        cur_len = _json_len(result)
        if cur_len <= MAX_RESPONSE_CHARS:
            return cur_len
        return _apply(0)

    return _apply(0)


def _shrink_dict_field_to_fit(result: dict[str, Any], key: str) -> int:
    orig = result.get(key)
    if not isinstance(orig, dict) or not orig:
        return _json_len(result)
    result["truncated"] = True

    # First pass: shrink nested lists/strings inside dict values while preserving keys.
    working = dict(orig)
    for dk, dv in list(working.items()):
        if isinstance(dv, list) and dv:
            working[dk] = _compact_nested_item(dv, max_str=160, max_list=4)
        elif isinstance(dv, dict) and dv:
            working[dk] = _compact_nested_item(dv, max_str=160, max_list=4)
        elif isinstance(dv, str) and len(dv) > 256:
            working[dk] = dv[:256]
    result[key] = working
    cur_len = _json_len(result)
    if cur_len <= MAX_RESPONSE_CHARS:
        return cur_len

    # Second pass: trim dict entries from the tail via binary search while keeping the dict key.
    items = list(working.items())

    def _apply(keep: int) -> int:
        result[key] = dict(items[:keep])
        return _json_len(result)

    if _apply(0) > MAX_RESPONSE_CHARS:
        return _json_len(result)

    lo, hi = 0, len(items)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if _apply(mid) <= MAX_RESPONSE_CHARS:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return _apply(best)


def _enforce_response_cap(payload: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Ensure final MCP-serialized JSON response stays strictly <= ``MAX_RESPONSE_CHARS``.

    Preserves the tool's declared return structure (never replaces the payload
    with a ``preview`` wrapper): shrinks auxiliary collections (such as ``toc``
    and ``available_sections``), summary text, list/dict collections (retaining
    the newest records for ascending time series), and non-body strings BEFORE
    shrinking primary paginated body text so body slices remain non-empty and
    ``next_offset_chars`` strictly advances.
    """
    cur_len = _json_len(payload)
    if cur_len <= MAX_RESPONSE_CHARS:
        return payload, cur_len

    result = dict(payload)
    has_primary_body = any(
        isinstance(result.get(k), str) and bool(result[k]) for k in _PRIMARY_BODY_FIELDS
    )

    # 1. Shrink auxiliary TOC/section lists first so body text keeps its budget.
    for key in _AUXILIARY_LIST_FIELDS:
        if isinstance(result.get(key), list) and result[key]:
            cur_len = _shrink_list_field_to_fit(result, key)
            if cur_len <= MAX_RESPONSE_CHARS:
                return result, cur_len

    # 2. Shrink secondary summary text before main data collections or primary body.
    if isinstance(result.get("summary"), str) and result["summary"]:
        cur_len = _shrink_string_field_to_fit(result, "summary", update_offset=False)
        if cur_len <= MAX_RESPONSE_CHARS:
            return result, cur_len

    # 3. Shrink remaining list collections (retaining newest tail for ascending time series).
    seen_list_keys: set[str] = set(_AUXILIARY_LIST_FIELDS)
    ordered_list_keys = [
        k
        for k in _PRIORITY_LIST_FIELDS
        if k not in seen_list_keys and isinstance(result.get(k), list)
    ] + [
        k
        for k, v in result.items()
        if isinstance(v, list)
        and k not in seen_list_keys
        and k not in _PRIORITY_LIST_FIELDS
    ]
    for key in ordered_list_keys:
        if key in seen_list_keys:
            continue
        seen_list_keys.add(key)
        cur_len = _shrink_list_field_to_fit(result, key)
        if cur_len <= MAX_RESPONSE_CHARS:
            return result, cur_len

    # 4. Shrink dict collections (e.g. metadata, concepts, series, snapshot) while preserving keys.
    ordered_dict_keys = [
        k for k in _PRIORITY_DICT_FIELDS if isinstance(result.get(k), dict)
    ] + [
        k
        for k, v in result.items()
        if isinstance(v, dict) and k not in _PRIORITY_DICT_FIELDS
    ]
    for key in ordered_dict_keys:
        cur_len = _shrink_dict_field_to_fit(result, key)
        if cur_len <= MAX_RESPONSE_CHARS:
            return result, cur_len

    # 5. If primary body text is present, shrink oversized non-body strings first.
    if has_primary_body:
        for key in list(result.keys()):
            if key in _PRIMARY_BODY_FIELDS or key in _PRESERVED_SCALAR_KEYS:
                continue
            if isinstance(result.get(key), str) and len(result[key]) > 256:
                cur_len = _shrink_string_field_to_fit(result, key, update_offset=False)
                if cur_len <= MAX_RESPONSE_CHARS:
                    return result, cur_len

    # 6. Shrink primary body text fields using exact final JSON length; advance next_offset_chars.
    for key in _PRIMARY_BODY_FIELDS:
        if key in result and isinstance(result[key], str) and result[key]:
            cur_len = _shrink_string_field_to_fit(result, key, update_offset=True)
            if cur_len <= MAX_RESPONSE_CHARS:
                return result, cur_len

    # 7. Shrink any remaining oversized string fields (non-identifier strings first, then all).
    for pass_preserved in (False, True):
        for key in list(result.keys()):
            if not isinstance(result.get(key), str):
                continue
            if not pass_preserved and key in _PRESERVED_SCALAR_KEYS:
                continue
            cur_len = _shrink_string_field_to_fit(
                result, key, update_offset=(key in _PRIMARY_BODY_FIELDS)
            )
            if cur_len <= MAX_RESPONSE_CHARS:
                return result, cur_len

    # 5. Final structural safety invariant (pathological payload with excessive keys):
    # keep declared container shapes and core keys, dropping excess tail keys until <= cap.
    result["truncated"] = True
    for key in reversed(list(result.keys())):
        if key == "truncated":
            continue
        if _json_len(result) <= MAX_RESPONSE_CHARS:
            break
        val = result[key]
        if isinstance(val, list) and val:
            result[key] = []
        elif isinstance(val, dict) and val:
            result[key] = {}
        elif key not in _PRESERVED_SCALAR_KEYS:
            result.pop(key, None)
    while _json_len(result) > MAX_RESPONSE_CHARS and len(result) > 1:
        drop_key = next((k for k in reversed(list(result.keys())) if k != "truncated"), None)
        if drop_key is None:
            break
        result.pop(drop_key, None)

    final_len = _json_len(result)
    return result, final_len


def _normalize_uuid_or_none(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError):
        return None


async def _write_audit_log_row(record: dict[str, Any]) -> None:
    """Persist one row into ``dalton_mcp_audit_logs``."""
    async with get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO dalton_mcp_audit_logs (
                    id, user_id, user_tier, grant_id, client_id, caller_ip,
                    tool_name, args_summary, status, error_code,
                    duration_ms, response_chars, deduplicated, upstream_sources
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s, %s
                )
                """,
                (
                    record["id"],
                    record["user_id"],
                    record["user_tier"],
                    record["grant_id"],
                    record["client_id"],
                    record["caller_ip"],
                    record["tool_name"],
                    Json(record["args_summary"]),
                    record["status"],
                    record["error_code"],
                    record["duration_ms"],
                    record["response_chars"],
                    record["deduplicated"],
                    record["upstream_sources"],
                ),
            )


async def _persist_audit_safe(record: dict[str, Any]) -> None:
    try:
        await _write_audit_log_row(record)
    except Exception as exc:
        logger.warning(
            "Failed to persist dalton_mcp_audit_logs row for tool=%s user_id=%s: %s",
            record.get("tool_name"),
            record.get("user_id"),
            exc,
        )


def _schedule_audit(record: dict[str, Any]) -> None:
    """Emit structured log and schedule non-blocking DB write for an audit record."""
    logger.info(
        "mcp_gateway.tool_call tool=%s user_id=%s tier=%s status=%s error_code=%s "
        "duration_ms=%d response_chars=%d deduplicated=%s",
        record["tool_name"],
        record["user_id"],
        record["user_tier"],
        record["status"],
        record["error_code"],
        record["duration_ms"],
        record["response_chars"],
        record["deduplicated"],
    )
    if len(_AUDIT_TASKS) >= _MAX_PENDING_AUDIT_TASKS:
        logger.warning(
            "Dropping dalton_mcp_audit_logs DB write because pending queue reached %d",
            _MAX_PENDING_AUDIT_TASKS,
        )
        return
    try:
        task = asyncio.create_task(
            _persist_audit_safe(record),
            name=f"mcp-audit-{record['tool_name']}",
        )
    except RuntimeError:
        return
    _AUDIT_TASKS.add(task)
    task.add_done_callback(_AUDIT_TASKS.discard)


async def flush_audit_tasks() -> None:
    """Await any pending background audit DB writes (for tests or shutdown)."""
    pending = list(_AUDIT_TASKS)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def _map_http_exception(exc: HTTPException) -> McpToolError:
    status_code = exc.status_code
    if status_code == 404:
        return McpToolError(
            "not_found",
            "请求的资源不存在或无权访问。",
            retryable=False,
            audit_status="tool_error",
        )
    if status_code == 403:
        return McpToolError(
            "forbidden",
            "无权执行该操作或访问目标资源。",
            retryable=False,
            audit_status="forbidden",
        )
    if status_code == 401:
        return McpToolError(
            "unauthenticated",
            "身份验证无效或已过期，请重新授权。",
            retryable=False,
            audit_status="forbidden",
        )
    if status_code == 409:
        return McpToolError(
            "conflict",
            "目标资源当前状态冲突，请稍后重试。",
            retryable=True,
            retry_after_s=5,
            audit_status="tool_error",
        )
    if status_code == 413:
        return McpToolError(
            "file_too_large",
            "目标文件过大，无法直接读取，请通过网页端下载查看。",
            retryable=False,
            audit_status="tool_error",
        )
    if status_code == 415:
        return McpToolError(
            "unsupported_media_type",
            "该文件为二进制或不支持文本读取的格式，请通过网页端链接下载查看。",
            retryable=False,
            audit_status="tool_error",
        )
    if status_code in (400, 422):
        return McpToolError(
            "invalid_argument",
            "请求参数无效，请检查后重试。",
            retryable=False,
            audit_status="tool_error",
        )
    if status_code == 429:
        return McpToolError(
            "rate_limited",
            "请求过于频繁，请稍后重试。",
            retryable=True,
            retry_after_s=30,
            audit_status="rate_limited",
        )
    if status_code == 503:
        return McpToolError(
            "service_unavailable",
            "服务暂时不可用，请稍后重试。",
            retryable=True,
            retry_after_s=15,
            audit_status="tool_error",
        )
    return McpToolError(
        "internal_error",
        "服务处理请求时发生错误，请稍后重试。",
        retryable=True,
        retry_after_s=5,
        audit_status="tool_error",
    )


_REFUSED_THREAD_CLEANUP_TIMEOUT_S = 3.0


async def refused_dispatch(
    thread_id: str, *, request_key: str, status_code: int, message: str
) -> McpToolError:
    """The send endpoint refused a dispatch whose thread the gateway made first.

    Its own admission decides; this only removes the empty thread (upstream
    ``delete_unused_thread`` keeps it if a copy under the same key was admitted)
    and says why it was refused.
    """
    try:
        # Bounded so a slow cleanup cannot turn the refusal into a tool timeout.
        await asyncio.wait_for(
            conv_db.delete_unused_thread(thread_id, request_key=request_key),
            timeout=_REFUSED_THREAD_CLEANUP_TIMEOUT_S,
        )
    except Exception:
        logger.warning("mcp dispatch: failed to remove refused thread %s", thread_id, exc_info=True)
    if status_code in (403, 429, 503):
        return _map_http_exception(HTTPException(status_code=status_code))
    return McpToolError(
        "dispatch_failed",
        message,
        retryable=status_code >= 500,
        retry_after_s=10 if status_code >= 500 else None,
    )


async def run_tool(
    tool_name: str,
    *,
    scope: str,
    kind: Literal["read", "task", "data", "paid"],
    args_summary: dict[str, Any],
    fn: Callable[[], Awaitable[dict[str, Any]]],
    upstream_sources: list[str] | None = None,
    defer_task_admission: bool = False,
) -> dict[str, Any]:
    """Execute an MCP gateway tool call with scope, rate-limit, timeout, cap, and audit."""
    started_mono = time.monotonic()
    safe_args = sanitize_args_summary(args_summary)
    sources = list(upstream_sources) if upstream_sources else []
    grant_id = _normalize_uuid_or_none(current_mcp_grant_id())
    caller_ip = _current_caller_ip.get()

    required_scopes = tuple(s for s in str(scope or "").split() if s)
    try:
        principal = require_mcp_principal(*required_scopes)
    except PermissionError:
        existing = current_mcp_principal()
        if existing is not None:
            tier = "external"
            try:
                async with asyncio.timeout(TOOL_TIMEOUT_SECONDS):
                    tier = await get_user_tier(existing.user_id)
            except BaseException:
                tier = "external"
            err_result = make_tool_error(
                "insufficient_scope",
                "当前授权令牌缺少调用该工具所需的权限范围，请重新授权。",
                retryable=False,
                retry_after_s=None,
            )
            _schedule_audit(
                {
                    "id": str(uuid4()),
                    "user_id": existing.user_id,
                    "user_tier": tier,
                    "grant_id": grant_id,
                    "client_id": existing.client_id,
                    "caller_ip": caller_ip,
                    "tool_name": tool_name,
                    "args_summary": safe_args,
                    "status": "forbidden",
                    "error_code": "insufficient_scope",
                    "duration_ms": max(0, int((time.monotonic() - started_mono) * 1000)),
                    "response_chars": len(err_result.content[0].text),  # type: ignore[union-attr]
                    "deduplicated": False,
                    "upstream_sources": sources,
                }
            )
            return err_result  # type: ignore[return-value]
        return make_tool_error(  # type: ignore[return-value]
            "unauthenticated",
            "未认证的请求，请先完成授权登录。",
            retryable=False,
            retry_after_s=None,
        )

    user_tier = "external"

    def _emit_error(err: McpToolError) -> CallToolResult:
        res = make_tool_error(
            err.error,
            err.message,
            retryable=err.retryable,
            retry_after_s=err.retry_after_s,
            extra=err.extra,
        )
        _schedule_audit(
            {
                "id": str(uuid4()),
                "user_id": principal.user_id,
                "user_tier": user_tier,
                "grant_id": grant_id,
                "client_id": principal.client_id,
                "caller_ip": caller_ip,
                "tool_name": tool_name,
                "args_summary": safe_args,
                "status": err.audit_status,
                "error_code": err.error,
                "duration_ms": max(0, int((time.monotonic() - started_mono) * 1000)),
                "response_chars": len(res.content[0].text),  # type: ignore[union-attr]
                "deduplicated": False,
                "upstream_sources": sources,
            }
        )
        return res

    try:
        async with asyncio.timeout(TOOL_TIMEOUT_SECONDS):
            try:
                user_tier = await get_user_tier(principal.user_id)
            except Exception:
                user_tier = "external"

            if kind == "task":
                await _enforce_rate_limits(
                    user_id=principal.user_id,
                    user_tier=user_tier,
                    kind=kind,
                    include_task_admission=False,
                )
                if defer_task_admission:
                    raw_result = await fn()
                else:
                    async with task_dispatch_admission(
                        user_id=principal.user_id,
                        user_tier=user_tier,
                    ):
                        raw_result = await fn()
            else:
                await _enforce_rate_limits(
                    user_id=principal.user_id,
                    user_tier=user_tier,
                    kind=kind,
                )
                raw_result = await fn()
    except McpToolError as exc:
        return _emit_error(exc)  # type: ignore[return-value]
    except HTTPException as exc:
        return _emit_error(_map_http_exception(exc))  # type: ignore[return-value]
    except PermissionError:
        return _emit_error(  # type: ignore[return-value]
            McpToolError(
                "forbidden",
                "无权执行该操作或访问目标资源。",
                retryable=False,
                audit_status="forbidden",
            )
        )
    except asyncio.TimeoutError:
        return _emit_error(  # type: ignore[return-value]
            McpToolError(
                "timeout",
                "工具执行超时（28秒），请缩小查询范围或稍后重试。",
                retryable=True,
                retry_after_s=5,
                audit_status="timeout",
            )
        )
    except Exception:
        logger.exception(
            "Unhandled error in MCP tool=%s user_id=%s",
            tool_name,
            principal.user_id,
        )
        return _emit_error(  # type: ignore[return-value]
            McpToolError(
                "internal_error",
                "服务处理请求时发生错误，请稍后重试。",
                retryable=True,
                retry_after_s=5,
                audit_status="tool_error",
            )
        )

    if not isinstance(raw_result, dict):
        raw_result = {"result": raw_result}

    bounded, response_chars = _enforce_response_cap(raw_result)
    deduplicated = bool(bounded.get("deduplicated", False))

    _schedule_audit(
        {
            "id": str(uuid4()),
            "user_id": principal.user_id,
            "user_tier": user_tier,
            "grant_id": grant_id,
            "client_id": principal.client_id,
            "caller_ip": caller_ip,
            "tool_name": tool_name,
            "args_summary": safe_args,
            "status": "ok",
            "error_code": None,
            "duration_ms": max(0, int((time.monotonic() - started_mono) * 1000)),
            "response_chars": response_chars,
            "deduplicated": deduplicated,
            "upstream_sources": sources,
        }
    )
    return bounded


__all__ = [
    "DEFAULT_SLICE_CHARS",
    "MAX_RESPONSE_CHARS",
    "MAX_SLICE_CHARS",
    "McpToolError",
    "TOOL_TIMEOUT_SECONDS",
    "ToolKind",
    "extract_markdown_toc_and_section",
    "flush_audit_tasks",
    "hash_text_for_audit",
    "make_tool_error",
    "refused_dispatch",
    "run_tool",
    "sanitize_args_summary",
    "slice_text",
    "task_dispatch_admission",
]
