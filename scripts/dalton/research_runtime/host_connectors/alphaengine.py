"""Commercial AlphaEngine host connector (`/mcp/alphaengine`, macOS host-only, excluded from Core).

Implements full parity with `researchdata_bridge.py` for AlphaEngine (9 operations + `transcript`):
- Exclusive ownership lock (`.alphaengine.owner.lock`) & `handoff-journal.json` awareness
- SQLite WAL v4 search cache (`AlphaEngineSearchCache`), singleflight dedup, 7-day stale fallback
- Fair concurrency limiter, search circuit breaker (`AlphaEngineSearchCircuitBreaker`)
- Session soft reminder (`AlphaEngineCompanySearchTracker`) & daily team query log
- Single-lock 5-field `get_document` usage sync (`ae_daily_usage` + `bridge-usage.json`)
- Per-call JSONL usage ledger (`alphaengine_usage.jsonl`, 32 MiB rotation + fsync)
- In-process prepare-handoff (`GET/POST /admin/alphaengine/prepare-handoff`) sealing SQLite & WAL checkpoint
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import sys
import threading
import time
import uuid
from typing import Any

import httpx

from src.dalton.capabilities import CapabilityId
from src.dalton.research_host.auth import CURRENT_CALLER_HEADERS, CURRENT_CALLER_IDENTITY

_RUNTIME_DIR = str(Path(__file__).resolve().parent.parent)
_SCRIPTS_DALTON_DIR = str(Path(__file__).resolve().parent.parent.parent)
for _p in (_RUNTIME_DIR, _SCRIPTS_DALTON_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import alphaengine_search_cache as _ae_cache  # noqa: E402
import legacy_shared as _legacy_shared  # noqa: E402
import log_redaction as _log_redaction  # noqa: E402
from alphaengine_lock import (  # noqa: E402
    AlphaEngineLockBusyError,
    AlphaEngineOwnerLock,
    AlphaEngineStandbyError,
    OWNER_RESEARCH_HOST,
    active_receipt_write_threads,
    consume_handoff_receipt_atomic,
    drain_and_release_alphaengine_owner_lock,
    is_handoff_receipt_valid,
    read_alphaengine_target_owner,
    read_handoff_receipt,
    read_ownership_journal,
    resolve_alphaengine_asset_paths,
    resolve_ownership_file,
    run_thread_uninterruptible,
    write_handoff_receipt_atomic,
)

logger = logging.getLogger("dalton-research-host.alphaengine")

DEFAULT_ALPHAENGINE_UPSTREAM_URL = "http://127.0.0.1:8950/mcp"
DEFAULT_SEARCH_TIMEOUT_S = 240.0
DEFAULT_LONG_TIMEOUT_S = 600.0
TRANSCRIPT_TYPE_ID = "IND_SECOND_5FA442AE"
_USAGE_LEDGER_MAX_BYTES = 32 * 1024 * 1024

_CALL_TITLE_RE = re.compile(
    r"(?:\b[1-4]Q|\bQ[1-4])\s*'?(?:FY)?\s*\d{2,4}|\bFY\s?'?\d{2,4}|\bearnings\b|业绩.{0,6}会|电话会|说明会",
    re.I,
)
_CALLBACK_TITLE_RE = re.compile(r"call\s?back|回访|闭门会", re.I)

VALID_FILTER_TYPES: tuple[str, ...] = (
    "categories",
    "upstream_categories",
    "document_types",
    "sources",
    "industries",
    "companies",
    "regions",
    "watchlist_groups",
    "watchlist_stocks",
)

ALPHAENGINE_OPERATIONS: tuple[str, ...] = (
    "search_library",
    "get_document",
    "get_document_info",
    "list_attachments",
    "list_recording_tasks",
    "get_recording_status",
    "get_recording_task",
    "book_institution_meeting",
    "list_filters",
    "auth_status",
)

def _normalize_doc_id(raw: Any) -> str:
    text = str(raw or "").strip()
    if text.lower().startswith("alphaengine:"):
        text = text[len("alphaengine:") :].strip()
    return text


def _resolve_timeout_s(arguments: Mapping[str, Any], *, default_s: float, max_s: float) -> float:
    candidates: list[float] = []
    hdrs = CURRENT_CALLER_HEADERS.get() or {}
    raw_hdr_ms = str(hdrs.get("x-dalton-request-timeout-ms") or "").strip()
    if raw_hdr_ms:
        try:
            hdr_s = float(raw_hdr_ms) / 1000.0
            if hdr_s > 0:
                candidates.append(hdr_s)
        except ValueError:
            pass
    raw_arg = arguments.get("timeout")
    if isinstance(raw_arg, (int, float)) and not isinstance(raw_arg, bool) and float(raw_arg) > 0:
        candidates.append(float(raw_arg))
    if not candidates:
        return default_s
    return max(0.1, min(max_s, min(candidates)))


def _remaining_or_timeout(deadline_mono: float, *, label: str = "AlphaEngine") -> float:
    rem = deadline_mono - time.monotonic()
    if rem <= 0.0:
        raise asyncio.TimeoutError(f"{label} deadline exceeded")
    return rem


def _is_quota_error(payload: Mapping[str, Any]) -> bool:
    if bool(payload.get("ok")):
        return False
    is_q, _reason = _legacy_shared.classify_ae_search_breaker_signal("", payload)
    return is_q


def _format_os_error_detail(exc: OSError, *, fallback_path: object = None) -> str:
    """Format errno and path-sanitized filename(s) for filesystem OSError logs.

    Never emits freeform exception text so user queries cannot leak into logs.
    """
    parts: list[str] = []
    if exc.errno is not None:
        parts.append(f"errno={exc.errno}")
    safe_fn = _log_redaction.sanitize_log_path(getattr(exc, "filename", None))
    if not safe_fn and fallback_path is not None:
        safe_fn = _log_redaction.sanitize_log_path(fallback_path)
    safe_fn2 = _log_redaction.sanitize_log_path(getattr(exc, "filename2", None))
    if safe_fn:
        parts.append(f"path={safe_fn}")
    if safe_fn2:
        parts.append(f"path2={safe_fn2}")
    return " ".join(parts)


class FairConcurrencyLimiter:
    """In-process fair concurrency limiter (global ceiling, per-caller cap, automation reserve)."""

    def __init__(
        self,
        *,
        max_inflight: int = 6,
        max_inflight_per_caller: int = 2,
        automation_reserved: int = 2,
        max_inflight_unsigned: int = 1,
    ) -> None:
        self.max_inflight = max(1, int(max_inflight))
        self.max_inflight_per_caller = max(1, int(max_inflight_per_caller))
        self.max_inflight_unsigned = max(1, int(max_inflight_unsigned))
        self.automation_reserved = max(0, min(int(automation_reserved), self.max_inflight - 1))
        self._cond = asyncio.Condition()
        self._inflight: int = 0
        self._interactive_inflight: int = 0
        self._per_caller: dict[str, int] = {}
        self._queued: int = 0

    def _can_admit(self, caller_key: str, *, is_automation: bool) -> bool:
        if self._inflight >= self.max_inflight:
            return False
        if not is_automation:
            interactive_cap = self.max_inflight - self.automation_reserved
            if self._interactive_inflight >= interactive_cap:
                return False
        per_caller_cap = (
            self.max_inflight_unsigned
            if caller_key in ("unsigned", "anonymous")
            else self.max_inflight_per_caller
        )
        if self._per_caller.get(caller_key, 0) >= per_caller_cap:
            return False
        return True

    @asynccontextmanager
    async def acquire(
        self,
        caller_key: str,
        *,
        is_automation: bool = False,
        timeout_s: float | None = None,
    ):
        key = str(caller_key or "anonymous").strip() or "anonymous"
        deadline = time.monotonic() + float(timeout_s) if timeout_s is not None else None
        async with self._cond:
            self._queued += 1
            try:
                while not self._can_admit(key, is_automation=is_automation):
                    if deadline is not None:
                        rem = deadline - time.monotonic()
                        if rem <= 0.0:
                            raise asyncio.TimeoutError("AlphaEngine concurrency queue timed out")
                        await asyncio.wait_for(self._cond.wait(), timeout=rem)
                    else:
                        await self._cond.wait()
            finally:
                self._queued = max(0, self._queued - 1)
            self._inflight += 1
            if not is_automation:
                self._interactive_inflight += 1
            self._per_caller[key] = self._per_caller.get(key, 0) + 1
        try:
            yield
        finally:
            async with self._cond:
                self._inflight = max(0, self._inflight - 1)
                if not is_automation:
                    self._interactive_inflight = max(0, self._interactive_inflight - 1)
                cur = self._per_caller.get(key, 0) - 1
                if cur <= 0:
                    self._per_caller.pop(key, None)
                else:
                    self._per_caller[key] = cur
                self._cond.notify_all()

    def snapshot(self) -> dict[str, Any]:
        return {
            "global_inflight": self._inflight,
            "interactive_inflight": self._interactive_inflight,
            "total_queued": self._queued,
            "max_inflight": self.max_inflight,
            "max_inflight_per_caller": self.max_inflight_per_caller,
            "automation_reserved": self.automation_reserved,
        }


def _build_sources_from_alphaengine(operation: str, sc: Mapping[str, Any]) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = []
    seen: set[str] = set()
    if operation in ("search_library", "list_recording_tasks"):
        for item in (sc.get("results") or [])[:50]:
            if not isinstance(item, Mapping):
                continue
            doc_id = str(item.get("doc_id") or item.get("roadshow_id") or "").strip()
            if not doc_id or doc_id in seen:
                continue
            seen.add(doc_id)
            sources.append(
                {
                    "document_id": f"alphaengine:{doc_id}"[:200],
                    "identifier": f"alphaengine:{doc_id}"[:200],
                    "route": "alphaengine",
                    "source_type": "research_doc",
                    "identity": "broker_report",
                    "detail": "broker_report",
                    "publisher": str(item.get("source_name") or item.get("institution_name") or "AlphaEngine")[:120],
                    "provider": "dalton_alphaengine:AlphaEngine",
                    "title": str(item.get("title") or item.get("title_cn") or doc_id)[:300],
                    "as_of": str(item.get("publish_time") or "")[:10],
                    "private": True,
                }
            )
    elif operation in ("get_document", "get_document_info", "list_attachments"):
        meta = sc.get("metadata") if isinstance(sc.get("metadata"), Mapping) else sc
        doc_id = str(meta.get("doc_id") or sc.get("doc_id") or "").strip()
        if doc_id:
            sources.append(
                {
                    "document_id": f"alphaengine:{doc_id}"[:200],
                    "identifier": f"alphaengine:{doc_id}"[:200],
                    "route": "alphaengine",
                    "source_type": "research_doc",
                    "identity": "broker_report",
                    "detail": "broker_report",
                    "publisher": str(meta.get("source_name") or "AlphaEngine")[:120],
                    "provider": "dalton_alphaengine:AlphaEngine",
                    "title": str(meta.get("title") or meta.get("title_cn") or doc_id)[:300],
                    "as_of": str(meta.get("publish_time") or "")[:10],
                    "private": True,
                }
            )
    elif operation == "transcript":
        for item in (sc.get("transcripts") or [])[:50]:
            if not isinstance(item, Mapping):
                continue
            doc_id = str(item.get("doc_id") or "").strip()
            if not doc_id or doc_id in seen:
                continue
            seen.add(doc_id)
            sources.append(
                {
                    "document_id": f"alphaengine:{doc_id}"[:200],
                    "identifier": f"alphaengine:{doc_id}"[:200],
                    "route": "transcript",
                    "source_type": "research_doc",
                    "identity": "company",
                    "detail": str(item.get("kind") or "company_call"),
                    "publisher": "AlphaEngine",
                    "provider": "dalton_alphaengine:transcript",
                    "title": str(item.get("title") or doc_id)[:300],
                    "as_of": str(item.get("publish_time") or "")[:10],
                    "private": True,
                }
            )
    return sources


class AlphaEngineConnector:
    """Host-side AlphaEngine connector (`/mcp/alphaengine`, 10 ops + `transcript`)."""

    route_id = "alphaengine"
    server_name = "dalton_alphaengine"
    required_capabilities = (CapabilityId.ALPHAENGINE,)
    require_all_capabilities = True
    external_readable = True
    label_zh = "卖方研报与业绩会（AlphaEngine）"
    label_en = "Sell-Side Research (AlphaEngine)"
    description_zh = "卖方研究报告、机构会议记录与财报电话会转写。"
    description_en = "Sell-side research reports, institutional notes, and earnings transcripts."
    include_in_federated = True

    def __init__(
        self,
        *,
        cache_db: Path | str | None = None,
        usage_file: Path | str | None = None,
        alphaengine_usage_file: Path | str | None = None,
        query_log_dir: Path | str | None = None,
        ownership_file: Path | str | None = None,
        upstream_url: str = DEFAULT_ALPHAENGINE_UPSTREAM_URL,
        service_owner_id: str = OWNER_RESEARCH_HOST,
        http_client_factory: Callable[..., httpx.AsyncClient] | None = None,
        company_name_resolver: Callable[[str], str | None] | None = None,
        code_root: Path | str | None = None,
        max_inflight: int = 6,
        max_inflight_per_caller: int = 2,
        automation_reserved: int = 2,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        assets = resolve_alphaengine_asset_paths(environ=environ)
        self.code_root = (
            Path(code_root).expanduser().resolve()
            if code_root is not None
            else Path(__file__).resolve().parent.parent.resolve()
        )
        self.cache_db = Path(cache_db).expanduser().resolve() if cache_db else assets["cache_db"]
        self.usage_file = Path(usage_file).expanduser().resolve() if usage_file else assets["usage_file"]
        self.alphaengine_usage_file = (
            Path(alphaengine_usage_file).expanduser().resolve()
            if alphaengine_usage_file
            else assets["alphaengine_usage_file"]
        )
        self.query_log_dir = (
            Path(query_log_dir).expanduser().resolve() if query_log_dir else assets["query_log_dir"]
        )
        self.ownership_file = (
            resolve_ownership_file(ownership_file=ownership_file, environ=environ)
            if ownership_file is not None
            else None
        )
        self.service_owner_id = str(service_owner_id or OWNER_RESEARCH_HOST).strip()
        self.upstream_url = str(upstream_url or DEFAULT_ALPHAENGINE_UPSTREAM_URL).strip()
        self._http_client_factory = http_client_factory or httpx.AsyncClient
        self._company_name_resolver = company_name_resolver
        self._owner_lock = AlphaEngineOwnerLock(self.cache_db, service_name="dalton-research-host")
        self.lock_file = self._owner_lock.lock_file
        self.cache = _ae_cache.AlphaEngineSearchCache(
            self.cache_db,
            lock_check_fn=lambda: self._owner_lock.held,
        )
        self.breaker = _ae_cache.AlphaEngineSearchCircuitBreaker()
        self.company_tracker = _ae_cache.AlphaEngineCompanySearchTracker()
        self.query_logger = _ae_cache.AlphaEngineTeamQueryLogger(
            self.query_log_dir,
            lock_check_fn=lambda: self._owner_lock.held,
            sealed_check_fn=lambda: self.cache.sealed,
        )
        self.limiter = FairConcurrencyLimiter(
            max_inflight=max_inflight,
            max_inflight_per_caller=max_inflight_per_caller,
            automation_reserved=automation_reserved,
        )
        self._standby: bool = True
        self._recovery_failed: bool = False
        self._recovery_error: str | None = None
        self._draining: bool = False
        self._handoff_ready: bool = False
        self._handoff_in_progress: bool = False
        self._last_handoff_receipt: dict[str, Any] | None = None
        self._handoff_mgmt_lock = asyncio.Lock()
        self._handoff_op_lock = threading.Lock()
        self._inflight: int = 0
        self._inflight_searches: dict[str, asyncio.Task[dict[str, Any]]] = {}
        self._singleflight_runners: set[asyncio.Task[Any]] = set()
        self._usage_jsonl_lock = threading.Lock()
        self._usage_jsonl_write_threads: int = 0
        self._usage_jsonl_write_lock = threading.Lock()
        self._session_id: str | None = None
        self._environ = dict(environ) if environ is not None else None

    @property
    def lock_held(self) -> bool:
        return self._owner_lock.held

    @property
    def standby(self) -> bool:
        return self._standby

    @property
    def draining(self) -> bool:
        return self._draining

    @property
    def handoff_ready(self) -> bool:
        return self._handoff_ready

    @property
    def bg_tasks_count(self) -> int:
        live_sf = sum(1 for t in list(self._singleflight_runners) if not t.done())
        live_inf = sum(1 for t in list(self._inflight_searches.values()) if not t.done())
        return max(live_sf, live_inf)

    @property
    def active_write_threads(self) -> int:
        with self._usage_jsonl_write_lock:
            jsonl_wt = self._usage_jsonl_write_threads
        return (
            self.cache.active_write_threads
            + self.query_logger.active_write_threads
            + jsonl_wt
            + active_receipt_write_threads(self.cache_db)
        )

    def current_target_owner(self) -> str:
        return read_alphaengine_target_owner(
            ownership_file=self.ownership_file,
            environ=self._environ,
        )

    def _startup_initialize_owned(self) -> None:
        if not self.lock_held:
            raise AlphaEngineStandbyError("Cannot initialize owned AlphaEngine assets without lock")
        journal = read_ownership_journal(
            ownership_file=self.ownership_file,
            environ=self._environ,
        )
        # Always validate receipt against the persisted handoff journal's `operation_id`;
        # request body parameters MUST NOT override the journal value.
        eff_op_id = str(journal.get("operation_id") or "").strip()
        receipt = read_handoff_receipt(self.cache_db)
        valid_receipt = is_handoff_receipt_valid(receipt, expected_operation_id=eff_op_id)
        if valid_receipt:
            # Atomically consume receipt BEFORE opening/writing SQLite so any crash during
            # initial startup forces WAL recovery on the next restart.
            consumed = consume_handoff_receipt_atomic(
                self.cache_db,
                consumed_by=self.service_owner_id,
                operation_id=eff_op_id,
            )
            if consumed is None:
                self._recovery_failed = True
                self._recovery_error = "consume_handoff_receipt_failed"
                raise RuntimeError("Failed to atomically consume AlphaEngine handoff receipt")
            self._last_handoff_receipt = consumed
            self.cache._sealed = False
            if not self.cache.initialize_sync():
                self._recovery_failed = True
                self._recovery_error = "initialize_sync_failed"
                raise RuntimeError("AlphaEngine cache initialize_sync failed on valid receipt")
        else:
            # Missing, mismatched, already-consumed, or incomplete receipt -> run WAL recovery & quick_check
            rec = self.cache.wal_recover_and_check_sync()
            if not isinstance(rec, dict) or not rec.get("ok"):
                err_detail = (
                    f"quick_check={rec.get('quick_check')!r}, "
                    f"wal_checkpoint_busy={rec.get('wal_checkpoint_busy')!r}"
                    if isinstance(rec, dict)
                    else "wal_recover_returned_invalid"
                )
                self._recovery_failed = True
                self._recovery_error = err_detail
                logger.error(
                    "ALERT: AlphaEngineConnector WAL recovery failed (%s); refusing to open requests",
                    err_detail,
                )
                raise RuntimeError(f"AlphaEngine WAL recovery failed: {err_detail}")
        self.cache.sync_usage_ledger_on_startup_sync(self.usage_file)
        self._recovery_failed = False
        self._recovery_error = None
        self._draining = False
        self._handoff_ready = False

    def initialize_from_ownership(self, *, timeout_s: float = 2.0) -> bool:
        """Read `alphaengine_target_owner` first; acquire lock & open SQLite ONLY when owner matches."""
        with self._handoff_op_lock:
            target_owner = self.current_target_owner()
            if target_owner != self.service_owner_id:
                self._standby = True
                logger.info(
                    "AlphaEngineConnector starting in standby (alphaengine_target_owner=%s != %s)",
                    target_owner,
                    self.service_owner_id,
                )
                return False
            if self.lock_held:
                return not self._standby
            self._owner_lock.acquire(timeout_s=timeout_s)
            try:
                self._startup_initialize_owned()
            except Exception:
                self._owner_lock.release()
                self._standby = True
                self._recovery_failed = True
                raise
            self._standby = False
            return True

    def acquire_lock_for_handoff(self, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        """Admin handoff hook (sync core) for `POST /admin/alphaengine/acquire-lock`.

        When already holding `.alphaengine.owner.lock`, retries are idempotent: they return
        current state without re-running startup initialization and without clearing `draining`.
        """
        with self._handoff_op_lock:
            target_owner = self.current_target_owner()
            if target_owner != self.service_owner_id:
                return 409, {
                    "ok": False,
                    "status": "ownership_mismatch",
                    "error_code": "target_owner_mismatch",
                    "error": (
                        f"Cannot acquire AlphaEngine lock while alphaengine_target_owner={target_owner!r} "
                        f"(expected {self.service_owner_id!r})."
                    ),
                    "target_owner": target_owner,
                    "owner_lock_held": self.lock_held,
                    "standby": self._standby,
                    "draining": self._draining,
                    "handoff_ready": self._handoff_ready,
                }
            if self.lock_held or self._handoff_in_progress:
                return 200, {
                    "ok": True,
                    "status": "already_held",
                    "already_held": True,
                    "target_owner": target_owner,
                    "owner_lock_held": self.lock_held,
                    "standby": self._standby,
                    "draining": self._draining,
                    "handoff_ready": self._handoff_ready,
                }
            req = body if isinstance(body, dict) else {}
            raw_timeout = req.get("timeout_s", 5.0)
            try:
                timeout_s = max(0.1, min(30.0, float(raw_timeout)))
            except (TypeError, ValueError):
                timeout_s = 5.0
            self._owner_lock.acquire(timeout_s=timeout_s)
            try:
                self._startup_initialize_owned()
            except Exception as exc:
                self._owner_lock.release()
                self._standby = True
                self._recovery_failed = True
                os_detail = _format_os_error_detail(exc, fallback_path=self.cache_db) if isinstance(exc, OSError) else ""
                if os_detail:
                    logger.error(
                        "ALERT: AlphaEngine acquire-lock WAL recovery failed (%s %s)",
                        type(exc).__name__,
                        os_detail,
                    )
                else:
                    logger.error(
                        "ALERT: AlphaEngine acquire-lock WAL recovery failed (%s)",
                        type(exc).__name__,
                    )
                return 503, {
                    "ok": False,
                    "status": "wal_recovery_failed",
                    "error_code": "wal_recovery_failed",
                    "error": "AlphaEngine WAL recovery check failed; connector remains unavailable.",
                    "target_owner": target_owner,
                    "owner_lock_held": self.lock_held,
                    "standby": self._standby,
                    "draining": self._draining,
                    "handoff_ready": self._handoff_ready,
                }
            self._standby = False
            return 200, {
                "ok": True,
                "status": "lock_acquired",
                "already_held": False,
                "target_owner": target_owner,
                "owner_lock_held": self.lock_held,
                "standby": self._standby,
                "draining": self._draining,
                "handoff_ready": self._handoff_ready,
            }

    async def handle_acquire_lock(self, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        """Serialized async admin endpoint for `POST /admin/alphaengine/acquire-lock`.

        Shares `_handoff_mgmt_lock` with `handle_prepare_handoff` so acquire and prepare-handoff
        run strictly one at a time on the same management state machine.
        """
        async with self._handoff_mgmt_lock:
            return await run_thread_uninterruptible(self.acquire_lock_for_handoff, body)

    def release_owner_lock(self) -> None:
        with self._handoff_op_lock:
            self._standby = True
            self._owner_lock.release()

    async def _cancel_pending_search_tasks(self) -> None:
        tasks_by_id: dict[int, asyncio.Task[Any]] = {}
        for t in list(self._singleflight_runners):
            if isinstance(t, asyncio.Task) and not t.done():
                t.cancel()
                tasks_by_id[id(t)] = t
        for t in list(self._inflight_searches.values()):
            if isinstance(t, asyncio.Task) and not t.done():
                t.cancel()
                tasks_by_id[id(t)] = t
        self._singleflight_runners.clear()
        self._inflight_searches.clear()
        if tasks_by_id:
            await asyncio.gather(*tasks_by_id.values(), return_exceptions=True)

    async def shutdown(self) -> None:
        """Stop admission, drain in-flight management ops and write threads, then release `.owner.lock`."""

        def _stop_admission() -> None:
            with self._handoff_op_lock:
                self._draining = True
                self._standby = True

        await drain_and_release_alphaengine_owner_lock(
            stop_admission=_stop_admission,
            cancel_pending_tasks=self._cancel_pending_search_tasks,
            mgmt_lock=self._handoff_mgmt_lock,
            active_write_threads_fn=lambda: self.active_write_threads,
            bg_tasks_fn=lambda: self.bg_tasks_count,
            release_lock=self.release_owner_lock,
        )

    def _fsync_usage_jsonl_sync(self) -> None:
        with self._usage_jsonl_lock:
            if self.alphaengine_usage_file.is_file():
                try:
                    fd = os.open(str(self.alphaengine_usage_file), os.O_RDONLY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                except OSError:
                    pass
            if self.alphaengine_usage_file.parent.is_dir():
                try:
                    dfd = os.open(str(self.alphaengine_usage_file.parent), os.O_RDONLY)
                    try:
                        os.fsync(dfd)
                    finally:
                        os.close(dfd)
                except OSError:
                    pass

    def _count_tmp_files(self) -> int:
        total = 0
        for folder in {self.cache_db.parent, self.usage_file.parent}:
            if folder.is_dir():
                try:
                    total += sum(1 for c in folder.iterdir() if c.name.endswith(".tmp"))
                except OSError:
                    pass
        return total

    async def handle_prepare_handoff(
        self,
        method: str = "POST",
        body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """In-process controlled handoff preparation (`GET/POST /admin/alphaengine/prepare-handoff`, §6.5 (3) #3)."""
        if str(method).upper() == "GET":
            receipt = self._last_handoff_receipt or read_handoff_receipt(self.cache_db)
            return 200, {
                "ok": True,
                "handoff_ready": self._handoff_ready,
                "draining": self._draining,
                "owner_lock_held": self.lock_held,
                "standby": self._standby,
                "inflight": self._inflight,
                "alphaengine_bg_tasks": self.bg_tasks_count,
                "alphaengine_active_write_threads": self.active_write_threads,
                "sealed": self.cache.sealed,
                "tmp_files_count": self._count_tmp_files(),
                "receipt": receipt,
            }

        async with self._handoff_mgmt_lock:
            with self._handoff_op_lock:
                if not self.lock_held:
                    return 409, {
                        "ok": False,
                        "handoff_ready": False,
                        "status": "lock_not_held",
                        "error_code": "lock_not_acquired",
                        "draining": self._draining,
                        "owner_lock_held": False,
                        "standby": self._standby,
                        "error": "Cannot execute prepare-handoff without holding .alphaengine.owner.lock.",
                    }
                self._handoff_in_progress = True
                # Step 1: stop admitting new requests immediately
                self._draining = True
            try:
                req = body if isinstance(body, dict) else {}
                operation_id = str(req.get("operation_id") or uuid.uuid4().hex).strip()
                try:
                    wait_timeout_s = max(0.05, min(120.0, float(req.get("timeout_s", 30.0))))
                except (TypeError, ValueError):
                    wait_timeout_s = 30.0

                # Step 2: wait for inflight, bg_tasks, and active_write_threads to reach 0
                deadline = time.monotonic() + wait_timeout_s
                while (
                    self._inflight > 0
                    or self.bg_tasks_count > 0
                    or self.active_write_threads > 0
                ):
                    if time.monotonic() >= deadline:
                        self._handoff_ready = False
                        return 503, {
                            "ok": False,
                            "handoff_ready": False,
                            "status": "drain_timeout",
                            "error_code": "prepare_handoff_drain_timeout",
                            "draining": self._draining,
                            "inflight": self._inflight,
                            "alphaengine_bg_tasks": self.bg_tasks_count,
                            "alphaengine_active_write_threads": self.active_write_threads,
                            "owner_lock_held": self.lock_held,
                        }
                    await asyncio.sleep(0.02)

                if not self.lock_held:
                    self._handoff_ready = False
                    return 409, {
                        "ok": False,
                        "handoff_ready": False,
                        "status": "lock_not_held",
                        "error_code": "lock_not_acquired",
                        "draining": self._draining,
                        "owner_lock_held": False,
                        "standby": self._standby,
                        "error": "Lost .alphaengine.owner.lock before sealing cache.",
                    }

                # Step 3: verify 5-field usage sync under _usage_sync_lock, fsync logs, seal & WAL checkpoint(TRUNCATE)
                sync_res = await run_thread_uninterruptible(
                    self.cache.verify_and_sync_usage_sync, self.usage_file
                )
                await run_thread_uninterruptible(self._fsync_usage_jsonl_sync)
                await run_thread_uninterruptible(self.query_logger.fsync_all_sync)
                ckpt_res = await run_thread_uninterruptible(self.cache.seal_and_checkpoint_sync)

                busy = int(ckpt_res.get("wal_checkpoint_busy", 1))
                if not ckpt_res.get("ok") or busy != 0:
                    self._handoff_ready = False
                    return 409, {
                        "ok": False,
                        "handoff_ready": False,
                        "status": "wal_checkpoint_busy",
                        "error_code": "wal_checkpoint_busy",
                        "draining": self._draining,
                        "inflight": self._inflight,
                        "alphaengine_bg_tasks": self.bg_tasks_count,
                        "alphaengine_active_write_threads": self.active_write_threads,
                        "sealed": bool(ckpt_res.get("sealed", True)),
                        "wal_checkpoint_busy": busy,
                        "wal_checkpoint_log": ckpt_res.get("wal_checkpoint_log", 0),
                        "wal_checkpoint_checkpointed": ckpt_res.get("wal_checkpoint_checkpointed", 0),
                        "usage_synced": bool(sync_res.get("usage_synced", False)),
                    }

                if not self.lock_held:
                    self._handoff_ready = False
                    return 409, {
                        "ok": False,
                        "handoff_ready": False,
                        "status": "lock_not_held",
                        "error_code": "lock_not_acquired",
                        "draining": self._draining,
                        "owner_lock_held": False,
                        "error": "Lost .alphaengine.owner.lock before writing handoff receipt.",
                    }

                # Step 4: persist handoff completion receipt atomically (wait for thread exit even on cancel)
                receipt = {
                    "operation_id": operation_id,
                    "holder": self.service_owner_id,
                    "holder_pid": os.getpid(),
                    "sealed": True,
                    "consumed": False,
                    "wal_checkpoint_busy": 0,
                    "usage_synced": bool(sync_res.get("usage_synced", True)),
                    "sealed_at": datetime.now(timezone.utc).isoformat(),
                }
                await run_thread_uninterruptible(write_handoff_receipt_atomic, self.cache_db, receipt)
                self._last_handoff_receipt = receipt
                self._handoff_ready = True
                return 200, {
                    "ok": True,
                    "handoff_ready": True,
                    "status": "handoff_ready",
                    "draining": self._draining,
                    "owner_lock_held": self.lock_held,
                    "inflight": self._inflight,
                    "alphaengine_bg_tasks": self.bg_tasks_count,
                    "alphaengine_active_write_threads": self.active_write_threads,
                    "tmp_files_count": self._count_tmp_files(),
                    **receipt,
                }
            finally:
                with self._handoff_op_lock:
                    self._handoff_in_progress = False

    def _append_usage_jsonl_sync(self, entry: dict[str, Any]) -> None:
        with self._usage_jsonl_write_lock:
            self._usage_jsonl_write_threads += 1
        try:
            with self._usage_jsonl_lock:
                if not self.lock_held or self.cache.sealed:
                    return
                self.alphaengine_usage_file.parent.mkdir(parents=True, exist_ok=True)
                if (
                    self.alphaengine_usage_file.is_file()
                    and self.alphaengine_usage_file.stat().st_size >= _USAGE_LEDGER_MAX_BYTES
                ):
                    rotated = self.alphaengine_usage_file.with_suffix(
                        self.alphaengine_usage_file.suffix + ".1"
                    )
                    try:
                        rotated.unlink(missing_ok=True)
                    except OSError:
                        pass
                    self.alphaengine_usage_file.replace(rotated)
                fd = os.open(
                    str(self.alphaengine_usage_file),
                    os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                    0o600,
                )
                try:
                    os.write(fd, (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))
                    os.fsync(fd)
                finally:
                    os.close(fd)
        except Exception as exc:
            os_detail = (
                _format_os_error_detail(exc, fallback_path=self.alphaengine_usage_file)
                if isinstance(exc, OSError)
                else ""
            )
            if os_detail:
                logger.warning(
                    "Failed to append alphaengine usage ledger: %s %s",
                    type(exc).__name__,
                    os_detail,
                )
            else:
                logger.warning("Failed to append alphaengine usage ledger: %s", type(exc).__name__)
        finally:
            with self._usage_jsonl_write_lock:
                self._usage_jsonl_write_threads = max(0, self._usage_jsonl_write_threads - 1)

    async def _append_usage_jsonl(self, entry: dict[str, Any]) -> None:
        if not self.lock_held or self.cache.sealed:
            return
        await asyncio.to_thread(self._append_usage_jsonl_sync, entry)

    def health(self) -> dict[str, Any]:
        # Standby probe MUST ONLY read the atomically published JSON and NEVER open SQLite.
        if self._standby or not self.lock_held:
            usage_today: dict[str, Any] = self.cache.read_daily_usage_today_from_json_sync(self.usage_file)
        else:
            usage_today = self.cache.read_daily_usage_today_sync(self.usage_file)
        return {
            "owner_lock_held": self.lock_held,
            "standby": self._standby,
            "recovery_failed": self._recovery_failed,
            "target_owner": self.current_target_owner(),
            "draining": self._draining,
            "handoff_ready": self._handoff_ready,
            "inflight": self._inflight,
            "alphaengine_bg_tasks": self.bg_tasks_count,
            "alphaengine_active_write_threads": self.active_write_threads,
            "sealed": self.cache.sealed,
            "circuit_breaker": self.breaker.snapshot(),
            "concurrency": self.limiter.snapshot(),
            "usage_today": usage_today,
        }

    def list_tools(self) -> list[dict[str, Any]]:
        shared_params = {"type": "object", "description": "Operation-specific filter/paging params"}
        return [
            {
                "name": "search_library",
                "description": "Search AlphaEngine research library (sell-side reports, institution/personal meeting minutes, expert notes).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "ticker": {"type": "string"},
                        "start": {"type": "string"},
                        "end": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                        "timeout": {"type": "integer", "minimum": 1, "maximum": 600},
                        "params": shared_params,
                    },
                },
            },
            {
                "name": "get_document",
                "description": "Read AlphaEngine document text by doc_id with content_field and offset/max_chars paging.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "document": {"type": "string"},
                        "doc_id": {"type": "string"},
                        "timeout": {"type": "integer", "minimum": 1, "maximum": 600},
                        "params": shared_params,
                    },
                },
            },
            {
                "name": "get_document_info",
                "description": "Fetch metadata for an AlphaEngine document by doc_id.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "document": {"type": "string"},
                        "doc_id": {"type": "string"},
                        "params": shared_params,
                    },
                },
            },
            {
                "name": "list_attachments",
                "description": "List downloadable attachments for an AlphaEngine document by doc_id.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "document": {"type": "string"},
                        "doc_id": {"type": "string"},
                        "params": shared_params,
                    },
                },
            },
            {
                "name": "list_recording_tasks",
                "description": "List AlphaEngine meeting recording tasks (supports future dates).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "start": {"type": "string"},
                        "end": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                        "own_reservations_only": {"type": "boolean"},
                        "params": shared_params,
                    },
                },
            },
            {
                "name": "get_recording_status",
                "description": "Get summary counts and preview of AlphaEngine recording tasks.",
                "inputSchema": {"type": "object", "properties": {"params": shared_params}},
            },
            {
                "name": "get_recording_task",
                "description": "Get recording task detail by params.roadshow_id.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"roadshow_id": {"type": "string"}, "params": shared_params},
                },
            },
            {
                "name": "book_institution_meeting",
                "description": (
                    "Book an AlphaEngine institutional meeting recording (internal/admin callers only) when the user "
                    "asks to book or record a meeting, or when an automation extracts meeting details from an "
                    "invitation. Call with dry_run=true first and wait for user confirmation before submitting with "
                    "dry_run=false. After submission it checks the day's booked list automatically; when confirmed "
                    "is false or status is unknown, verify first with "
                    "list_recording_tasks(params={'own_reservations_only': true}) and pass force=true only after "
                    "confirming the booking is absent."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "start_time": {
                            "type": "string",
                            "description": "ISO start time (defaults to Asia/Shanghai when timezone is omitted).",
                        },
                        "topic": {"type": "string", "description": "Meeting topic."},
                        "link": {"type": "string", "description": "Meeting link (http/https)."},
                        "note": {"type": "string", "description": "Optional note such as meeting passcode."},
                        "dry_run": {
                            "type": "boolean",
                            "default": False,
                            "description": "Set true to preview formatted content for confirmation before submitting.",
                        },
                        "force": {
                            "type": "boolean",
                            "default": False,
                            "description": "Set true to bypass the 24-hour dedup record after checking list_recording_tasks.",
                        },
                        "params": shared_params,
                    },
                    "required": ["start_time", "topic", "link"],
                },
            },
            {
                "name": "list_filters",
                "description": (
                    "List AlphaEngine filter dictionaries across 9 filter_types: "
                    "categories, upstream_categories, document_types, sources, industries, "
                    "companies (requires params.query), regions, watchlist_groups, "
                    "watchlist_stocks (requires params.group_id)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "filter_type": {"type": "string", "enum": list(VALID_FILTER_TYPES)},
                        "params": shared_params,
                    },
                },
            },
            {
                "name": "auth_status",
                "description": "Check AlphaEngine desktop login / MCP authentication status.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "read_only": {"type": "boolean"},
                        "params": shared_params,
                    },
                },
            },
            {
                "name": "transcript",
                "description": "Search AlphaEngine earnings call transcripts by ticker (multi-page bounded scan).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "ticker": {"type": "string"},
                        "query": {"type": "string"},
                        "start": {"type": "string"},
                        "end": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                        "timeout": {"type": "integer", "minimum": 1, "maximum": 600},
                        "params": shared_params,
                    },
                    "required": ["ticker"],
                },
            },
        ]

    async def _call_upstream_mcp(
        self,
        operation: str,
        arguments: dict[str, Any],
        *,
        timeout_s: float,
    ) -> dict[str, Any]:
        rpc_body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": operation, "arguments": arguments},
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        async with self._http_client_factory(timeout=max(0.1, float(timeout_s)), trust_env=False) as client:
            resp = await asyncio.wait_for(
                client.post(self.upstream_url, json=rpc_body, headers=headers),
                timeout=max(0.1, float(timeout_s)),
            )
            if resp.headers.get("mcp-session-id"):
                self._session_id = resp.headers["mcp-session-id"].strip()
        raw_text = resp.text
        if resp.status_code >= 400:
            verdict = _legacy_shared.inspect_alphaengine_upstream_result(
                None,
                http_status_code=resp.status_code,
                raw_text=raw_text,
            )
            logger.warning(
                "AlphaEngine upstream HTTP error op=%s status_code=%s quota=%s",
                operation,
                resp.status_code,
                verdict["is_quota_or_rate_limit"],
            )
            out_http_err: dict[str, Any] = {
                "ok": False,
                "status": verdict["status"],
                "error_code": verdict["error_code"],
                "error": verdict["error_message"],
                "status_code": resp.status_code,
            }
            if verdict["breaker_reason"]:
                out_http_err["breaker_reason"] = verdict["breaker_reason"]
            return out_http_err
        if raw_text.lstrip().startswith("{"):
            msg = json.loads(raw_text)
        else:
            data_lines = [line[5:].strip() for line in raw_text.splitlines() if line.startswith("data:")]
            msg = json.loads(data_lines[-1]) if data_lines else {}
        if "error" in msg:
            err = msg["error"]
            raw_err_text = str(err.get("message") if isinstance(err, dict) else err)
            is_q, q_reason = _legacy_shared.classify_ae_search_breaker_signal(
                "", {"ok": False, "error": raw_err_text}, {"error_message": raw_err_text}
            )
            logger.warning(
                "AlphaEngine upstream RPC error op=%s quota=%s",
                operation,
                is_q,
            )
            out_rpc_err: dict[str, Any] = {
                "ok": False,
                "status": "rate_limited" if is_q else "error",
                "error_code": "rate_limited" if is_q else "alphaengine_upstream_rpc_error",
                "error": (
                    "AlphaEngine upstream rate limited; retry later."
                    if is_q
                    else "AlphaEngine upstream returned an RPC error."
                ),
            }
            if q_reason:
                out_rpc_err["breaker_reason"] = q_reason
            return out_rpc_err
        result_obj = msg.get("result") or {}
        verdict = _legacy_shared.inspect_alphaengine_upstream_result(
            result_obj if isinstance(result_obj, Mapping) else {}
        )
        if not verdict["ok"]:
            logger.warning(
                "AlphaEngine upstream tool error op=%s status=%s quota=%s",
                operation,
                verdict["status"],
                verdict["is_quota_or_rate_limit"],
            )
            err_status = verdict["status"]
            err_code = verdict["error_code"]
            err_message = verdict["error_message"]
            if operation == "book_institution_meeting" and isinstance(result_obj, Mapping):
                raw_tool_text = ""
                for blk in result_obj.get("content") or []:
                    if isinstance(blk, Mapping) and isinstance(blk.get("text"), str) and blk["text"].strip():
                        raw_tool_text = blk["text"].strip()
                        break
                if raw_tool_text.startswith("E_MISSING_CONFIG:"):
                    err_status = "error"
                    err_code = "missing_config"
                    err_message = raw_tool_text
                elif raw_tool_text.startswith(("E_BAD_START_TIME:", "E_BAD_LINK:", "E_BAD_ARGS:")):
                    err_status = "invalid_arguments"
                    err_code = "invalid_arguments"
                    err_message = raw_tool_text
            out_tool_err: dict[str, Any] = {
                "ok": False,
                "status": err_status,
                "error_code": err_code,
                "error": err_message,
            }
            if verdict.get("status_code") is not None:
                out_tool_err["status_code"] = verdict["status_code"]
            if verdict["breaker_reason"]:
                out_tool_err["breaker_reason"] = verdict["breaker_reason"]
            return out_tool_err
        sc_dict = verdict["sc_dict"]
        out: dict[str, Any] = {
            "ok": True,
            "status": "ok",
            "data": {"structuredContent": sc_dict},
            "operation": operation,
        }
        if isinstance(sc_dict.get("results"), list):
            rows = sc_dict["results"]
            out["results"] = rows
            out["returned"] = len(rows)
            out["cursor"] = sc_dict.get("cursor")
            out["has_more"] = bool(sc_dict.get("has_more", False))
            out["total_upstream"] = sc_dict.get("total_upstream", len(rows))
        sources = _build_sources_from_alphaengine(operation, sc_dict)
        if sources:
            out["_sources"] = sources
        return out

    def _build_stale_cache_response(
        self,
        stale: _ae_cache.CacheHit,
        stale_reason: str,
        *,
        op: str,
    ) -> dict[str, Any]:
        """Build a stale-cache fallback response reusing legacy `strip_cursor` and stale hints."""
        now = self.cache._now_fn()
        cached_at_str = _ae_cache.iso_utc(stale.fetched_at)
        res = _ae_cache.strip_cursor(stale.payload, op=op)
        res["stale"] = True
        res["stale_reason"] = stale_reason
        res["cached_at"] = cached_at_str
        res["_bridge_cache"] = {
            "status": "stale",
            "fetched_at": cached_at_str,
            "cached_at": cached_at_str,
            "age_seconds": round(max(0.0, now - stale.fetched_at), 3),
            "expires_at": _ae_cache.iso_utc(stale.expires_at),
            "stale": True,
            "stale_reason": stale_reason,
        }
        if op == _ae_cache.OP_TRANSCRIPT:
            cov = res.get("coverage")
            data_cov = res["data"].get("coverage") if isinstance(res.get("data"), dict) else None
            eff_cov = cov if isinstance(cov, dict) else (data_cov if isinstance(data_cov, dict) else None)
            if isinstance(eff_cov, dict) and eff_cov.get("complete") is False:
                cands = _legacy_shared.extract_transcript_candidates(res)
                _legacy_shared.classify_transcript_payload(
                    res,
                    coverage=eff_cov,
                    candidates=cands,
                    stale_cursor_reason=_ae_cache.cursor_unavailable_reason(res) or "stale",
                    stale_cursor_note=_ae_cache.STALE_CURSOR_NOTE,
                )
                if isinstance(eff_cov.get("warnings"), list):
                    cleaned_warnings = list(eff_cov["warnings"])
                    res["warnings"] = cleaned_warnings
                    if isinstance(cov, dict):
                        cov["warnings"] = list(cleaned_warnings)
                    if isinstance(data_cov, dict):
                        data_cov["warnings"] = list(cleaned_warnings)
        elif op == _ae_cache.OP_SEARCH_LIBRARY:
            if _ae_cache.cursor_unavailable_reason(res):
                res["pagination_note"] = _ae_cache.STALE_CURSOR_NOTE
                if res.get("hint") or (res.get("has_more") is True and not res.get("results")):
                    res["hint"] = _ae_cache.STALE_CURSOR_NOTE
        return res

    def _resolve_rate_limit_bucket(self, caller_key: str) -> tuple[str, bool]:
        """Resolve `(bucket_key, is_automation)` matching legacy bridge `_resolve_caller_routing`.

        Uses the HMAC-verified `CURRENT_CALLER_IDENTITY` populated by host dispatch so
        concurrent workspaces belonging to the same user receive independent `ws:<workspace>`
        rate-limit buckets and never contend on a shared `user:<user>` slot. Unverified
        requests always share the `unsigned` interactive bucket.
        """
        verified = CURRENT_CALLER_IDENTITY.get()
        if verified is not None:
            if not verified.verified:
                return "unsigned", False
            return verified.workspace_caller_key, verified.is_automation
        ck = str(caller_key or "").strip()
        if not ck or ck in ("anonymous", "unsigned"):
            return "unsigned", False
        return ck, False

    def _resolve_caller_identity(self, caller_key: str) -> dict[str, str]:
        """Resolve verified caller identity (`user`, `workspace`, `thread`).

        Prefers the HMAC-verified `CURRENT_CALLER_IDENTITY` populated by host dispatch.
        Never maps `user:<id>` or `anonymous` into `thread`, keeping soft-reminder isolation
        strictly thread-first with workspace fallback (matching legacy bridge).
        """
        verified = CURRENT_CALLER_IDENTITY.get()
        if verified is not None:
            if not verified.verified:
                return {}
            out: dict[str, str] = {}
            if verified.user:
                out["user"] = verified.user
            if verified.workspace:
                out["workspace"] = verified.workspace
            if verified.thread:
                out["thread"] = verified.thread
            return out

        hdrs = CURRENT_CALLER_HEADERS.get() or {}
        thread_id = str(hdrs.get("x-dalton-thread-id") or "").strip()
        workspace_id = str(hdrs.get("x-dalton-workspace-id") or "").strip()
        user_id = ""
        ck = str(caller_key or "").strip()
        if ck and ck != "anonymous":
            if ck.startswith("thread:"):
                thread_id = thread_id or ck[len("thread:") :].strip()
            elif ck.startswith("workspace:"):
                workspace_id = workspace_id or ck[len("workspace:") :].strip()
            elif ck.startswith("ws:"):
                workspace_id = workspace_id or ck[len("ws:") :].strip()
            elif ck.startswith("user:"):
                user_id = ck[len("user:") :].strip()
        out = {}
        if user_id:
            out["user"] = user_id
        if workspace_id:
            out["workspace"] = workspace_id
        if thread_id:
            out["thread"] = thread_id
        return out

    def _attach_session_soft_reminder(
        self,
        res: dict[str, Any],
        *,
        operation: str,
        arguments: dict[str, Any],
        caller_key: str,
    ) -> dict[str, Any]:
        """Evaluate AlphaEngineCompanySearchTracker and attach session soft reminder (`advice` / `advice_previous_docs`)."""
        params = arguments.get("params") if isinstance(arguments.get("params"), dict) else {}
        query_val = arguments.get("query") if arguments.get("query") not in (None, "") else params.get("query")
        keywords_val = params.get("keywords") if "keywords" in params else arguments.get("keywords")
        ticker_val = arguments.get("ticker") or ""
        is_personal = _ae_cache._is_personal_scope_request(params)
        raw_cursor = params.get("cursor") if "cursor" in params else arguments.get("cursor")
        cursor_val = raw_cursor.strip() if isinstance(raw_cursor, str) else raw_cursor
        has_cursor = cursor_val not in (None, "", [], {})
        try:
            ok_flag = bool(res.get("ok"))
            result_count, returned_docs = (
                _ae_cache.extract_search_result_docs(res, op=operation)
                if ok_flag
                else (0, [])
            )
            caller_identity = self._resolve_caller_identity(caller_key)
            advice_res = self.company_tracker.record_and_evaluate(
                caller_identity=caller_identity or None,
                query=query_val,
                keywords=keywords_val,
                ticker=ticker_val,
                raw_query=query_val,
                operation=operation,
                has_cursor=has_cursor,
                ok=ok_flag,
                result_count=result_count,
                returned_docs=returned_docs,
                is_personal=is_personal,
                record_docs=not is_personal,
                mode=str(arguments.get("mode") or "fetch"),
            )
            if advice_res.advice:
                res["advice"] = advice_res.advice
            if advice_res.previous_docs:
                res["advice_previous_docs"] = list(advice_res.previous_docs)
        except Exception as exc:
            os_detail = _format_os_error_detail(exc) if isinstance(exc, OSError) else ""
            if os_detail:
                logger.warning(
                    "AlphaEngine soft reminder evaluation failed: %s %s",
                    type(exc).__name__,
                    os_detail,
                )
            else:
                logger.warning("AlphaEngine soft reminder evaluation failed: %s", type(exc).__name__)
        return res

    async def _run_search_library_cached(
        self,
        arguments: dict[str, Any],
        *,
        caller_key: str,
        deadline_mono: float,
    ) -> dict[str, Any]:
        params = dict(arguments.get("params") or {})
        query_parts = [
            str(arguments.get("query") or params.get("query") or "").strip(),
            str(arguments.get("ticker") or "").strip(),
        ]
        merged_query = " ".join(p for p in dict.fromkeys(query_parts) if p)
        if merged_query:
            params["query"] = merged_query
        if arguments.get("start") and "date_from" not in params:
            params["date_from"] = str(arguments["start"]).strip()
        if arguments.get("end") and "date_to" not in params:
            params["date_to"] = str(arguments["end"]).strip()
        if arguments.get("limit") is not None and "limit" not in params:
            params["limit"] = max(1, min(50, int(arguments["limit"])))
        has_q = bool(str(params.get("query") or "").strip())
        params.setdefault("sort", "relevance" if has_q else "newest")
        params.setdefault("limit", 3)

        call_args = {
            "query": params.get("query", ""),
            "ticker": str(arguments.get("ticker") or "").strip(),
            "start": params.get("date_from"),
            "end": params.get("date_to"),
            "limit": params.get("limit"),
            "params": params,
        }
        plan = _ae_cache.prepare_alphaengine_search_request(
            call_args,
            op=_ae_cache.OP_SEARCH_LIBRARY,
            caller_user=caller_key,
        )
        upstream_params = {k: v for k, v in params.items() if k != "fresh"}

        # 1. Cache lookup (unless fresh=True or non-cacheable)
        if plan.cacheable and not plan.fresh:
            hit, _degraded = await self.cache.get(
                plan.cache_key,
                plan.base_key,
                plan.req_limit,
                op=_ae_cache.OP_SEARCH_LIBRARY,
                legacy_cache_key=plan.legacy_cache_key,
                legacy_base_key=plan.legacy_base_key,
            )
            if hit is not None:
                res = dict(hit.payload)
                res["_bridge_cache"] = {
                    "status": "hit",
                    "fetched_at": _ae_cache.iso_utc(hit.fetched_at),
                    "age_seconds": round(max(0.0, time.time() - hit.fetched_at), 1),
                    "expires_at": _ae_cache.iso_utc(hit.expires_at),
                }
                return self._attach_session_soft_reminder(
                    res,
                    operation=_ae_cache.OP_SEARCH_LIBRARY,
                    arguments=call_args,
                    caller_key=caller_key,
                )

        # 2. Circuit breaker check
        if self.breaker.is_open():
            if plan.cacheable:
                stale = await self.cache.get_stale(
                    plan.cache_key,
                    legacy_cache_key=plan.legacy_cache_key,
                    stale_reason="quota",
                )
                if stale is not None:
                    res = self._build_stale_cache_response(
                        stale, "quota", op=_ae_cache.OP_SEARCH_LIBRARY
                    )
                    return self._attach_session_soft_reminder(
                        res,
                        operation=_ae_cache.OP_SEARCH_LIBRARY,
                        arguments=call_args,
                        caller_key=caller_key,
                    )
            return {
                "ok": False,
                "status": "breaker_open",
                "error_code": "breaker_open",
                "error": f"AlphaEngine search circuit breaker open ({self.breaker.remaining_seconds():.0f}s remaining)",
            }

        # 3. Singleflight deduplication
        sf_key = plan.cache_key if plan.cacheable else ""
        existing_task = self._inflight_searches.get(sf_key) if sf_key else None
        if existing_task is not None and not existing_task.done():
            try:
                rem_sf = _remaining_or_timeout(deadline_mono, label="AlphaEngine singleflight")
                sf_res = dict(await asyncio.wait_for(asyncio.shield(existing_task), timeout=rem_sf))
                return self._attach_session_soft_reminder(
                    sf_res,
                    operation=_ae_cache.OP_SEARCH_LIBRARY,
                    arguments=call_args,
                    caller_key=caller_key,
                )
            except asyncio.TimeoutError:
                if plan.cacheable:
                    stale = await self.cache.get_stale(
                        plan.cache_key,
                        legacy_cache_key=plan.legacy_cache_key,
                        stale_reason="upstream_timeout",
                    )
                    if stale is not None:
                        res = self._build_stale_cache_response(
                            stale, "upstream_timeout", op=_ae_cache.OP_SEARCH_LIBRARY
                        )
                        return self._attach_session_soft_reminder(
                            res,
                            operation=_ae_cache.OP_SEARCH_LIBRARY,
                            arguments=call_args,
                            caller_key=caller_key,
                        )
                return {"ok": False, "status": "timeout", "error_code": "upstream_timeout", "error": "AlphaEngine search timed out"}

        async def _execute_upstream() -> dict[str, Any]:
            try:
                rem_q = _remaining_or_timeout(deadline_mono, label="AlphaEngine queue")
                rate_bucket, is_auto = self._resolve_rate_limit_bucket(caller_key)
                async with self.limiter.acquire(rate_bucket, is_automation=is_auto, timeout_s=rem_q):
                    rem_up = _remaining_or_timeout(deadline_mono, label="AlphaEngine upstream")
                    res = await self._call_upstream_mcp("search_library", upstream_params, timeout_s=rem_up)
            except (asyncio.TimeoutError, httpx.TimeoutException):
                if plan.cacheable:
                    stale = await self.cache.get_stale(
                        plan.cache_key,
                        legacy_cache_key=plan.legacy_cache_key,
                        stale_reason="upstream_timeout",
                    )
                    if stale is not None:
                        return self._build_stale_cache_response(
                            stale, "upstream_timeout", op=_ae_cache.OP_SEARCH_LIBRARY
                        )
                return {
                    "ok": False,
                    "status": "timeout",
                    "error_code": "upstream_timeout",
                    "error": "AlphaEngine search timed out",
                }
            if res.get("ok"):
                self.breaker.record_success()
                if plan.cacheable and not self.cache.sealed and self.lock_held:
                    rows = res.get("results") if isinstance(res.get("results"), list) else []
                    saved = await self.cache.put(
                        cache_key=plan.cache_key,
                        base_key=plan.base_key,
                        op=_ae_cache.OP_SEARCH_LIBRARY,
                        user_scope=plan.user_scope,
                        req_limit=plan.req_limit,
                        result_count=len(rows),
                        has_more=bool(res.get("has_more", False)),
                        payload=res,
                        date_to=plan.date_to,
                    )
                    if saved is not None:
                        res["_bridge_cache"] = {
                            "status": "fresh" if plan.fresh else "miss",
                            "fetched_at": _ae_cache.iso_utc(saved[0]),
                            "age_seconds": 0.0,
                            "expires_at": _ae_cache.iso_utc(saved[1]),
                        }
            elif _is_quota_error(res):
                self.breaker.record_quota_failure(str(res.get("breaker_reason") or "rate_limited"))
                if plan.cacheable:
                    stale = await self.cache.get_stale(
                        plan.cache_key,
                        legacy_cache_key=plan.legacy_cache_key,
                        stale_reason="quota",
                    )
                    if stale is not None:
                        return self._build_stale_cache_response(
                            stale, "quota", op=_ae_cache.OP_SEARCH_LIBRARY
                        )
            return res

        runner_task = asyncio.create_task(_execute_upstream())
        self._singleflight_runners.add(runner_task)
        if sf_key:
            self._inflight_searches[sf_key] = runner_task
        try:
            res = await runner_task
        finally:
            self._singleflight_runners.discard(runner_task)
            if sf_key and self._inflight_searches.get(sf_key) is runner_task:
                self._inflight_searches.pop(sf_key, None)

        # Track team query log (non-personal scope, lock-checked)
        if not _ae_cache._is_personal_scope_request(params) and self.lock_held:
            await self.query_logger.log(
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "op": "search_library",
                    "query": _ae_cache.normalize_search_query(params.get("query")),
                    "ok": bool(res.get("ok")),
                    "cache": str((res.get("_bridge_cache") or {}).get("status") or ""),
                }
            )
        return self._attach_session_soft_reminder(
            res,
            operation=_ae_cache.OP_SEARCH_LIBRARY,
            arguments=call_args,
            caller_key=caller_key,
        )

    async def _run_transcript(
        self,
        arguments: dict[str, Any],
        *,
        caller_key: str,
        deadline_mono: float,
    ) -> dict[str, Any]:
        ticker = str(arguments.get("ticker") or "").strip()
        if not ticker:
            return {"ok": False, "status": "invalid_arguments", "error": "transcript requires ticker"}
        raw_query = str(arguments.get("query") or "").strip()
        names, search_query = await asyncio.to_thread(
            _legacy_shared.resolve_transcript_names_and_query,
            ticker,
            raw_query,
            code_root=self.code_root,
            company_name_resolver=self._company_name_resolver,
        )
        end = str(arguments.get("end") or "").strip() or _ae_cache.default_bridge_today()
        start = str(arguments.get("start") or "").strip()
        if not start:
            try:
                start = date.fromordinal(date.fromisoformat(end).toordinal() - 400).isoformat()
            except ValueError:
                start = end
        limit = max(1, min(50, int(arguments.get("limit") or 4)))

        tr_args = {
            "ticker": ticker,
            "query": raw_query,
            "start": start,
            "end": end,
            "limit": limit,
            "params": dict(arguments.get("params") or {}) if isinstance(arguments.get("params"), dict) else {},
        }
        plan = _ae_cache.prepare_alphaengine_search_request(
            tr_args,
            op=_ae_cache.OP_TRANSCRIPT,
            caller_user=caller_key,
        )

        # 1. Shared cache lookup (unless fresh=True)
        if plan.cacheable and not plan.fresh:
            hit, _degraded = await self.cache.get(
                plan.cache_key,
                plan.base_key,
                plan.req_limit,
                op=_ae_cache.OP_TRANSCRIPT,
                legacy_cache_key=plan.legacy_cache_key,
                legacy_base_key=plan.legacy_base_key,
            )
            if hit is not None:
                res = dict(hit.payload)
                res["_bridge_cache"] = {
                    "status": "hit",
                    "fetched_at": _ae_cache.iso_utc(hit.fetched_at),
                    "age_seconds": round(max(0.0, time.time() - hit.fetched_at), 1),
                    "expires_at": _ae_cache.iso_utc(hit.expires_at),
                }
                return self._attach_session_soft_reminder(
                    res,
                    operation=_ae_cache.OP_TRANSCRIPT,
                    arguments=tr_args,
                    caller_key=caller_key,
                )

        # 2. Shared circuit breaker check
        if self.breaker.is_open():
            if plan.cacheable:
                stale = await self.cache.get_stale(
                    plan.cache_key,
                    legacy_cache_key=plan.legacy_cache_key,
                    stale_reason="quota",
                )
                if stale is not None:
                    res = self._build_stale_cache_response(
                        stale, "quota", op=_ae_cache.OP_TRANSCRIPT
                    )
                    return self._attach_session_soft_reminder(
                        res,
                        operation=_ae_cache.OP_TRANSCRIPT,
                        arguments=tr_args,
                        caller_key=caller_key,
                    )
            return {
                "ok": False,
                "status": "breaker_open",
                "error_code": "breaker_open",
                "error": f"AlphaEngine search circuit breaker open ({self.breaker.remaining_seconds():.0f}s remaining)",
            }

        # 3. Singleflight deduplication
        sf_key = plan.cache_key if plan.cacheable else ""
        existing_task = self._inflight_searches.get(sf_key) if sf_key else None
        if existing_task is not None and not existing_task.done():
            try:
                rem_sf = _remaining_or_timeout(deadline_mono, label="AlphaEngine transcript singleflight")
                sf_res = dict(await asyncio.wait_for(asyncio.shield(existing_task), timeout=rem_sf))
                return self._attach_session_soft_reminder(
                    sf_res,
                    operation=_ae_cache.OP_TRANSCRIPT,
                    arguments=tr_args,
                    caller_key=caller_key,
                )
            except asyncio.TimeoutError:
                if plan.cacheable:
                    stale = await self.cache.get_stale(
                        plan.cache_key,
                        legacy_cache_key=plan.legacy_cache_key,
                        stale_reason="upstream_timeout",
                    )
                    if stale is not None:
                        res = self._build_stale_cache_response(
                            stale, "upstream_timeout", op=_ae_cache.OP_TRANSCRIPT
                        )
                        return self._attach_session_soft_reminder(
                            res,
                            operation=_ae_cache.OP_TRANSCRIPT,
                            arguments=tr_args,
                            caller_key=caller_key,
                        )
                return {"ok": False, "status": "timeout", "error_code": "upstream_timeout", "error": "AlphaEngine transcript timed out"}

        async def _execute_transcript_pages() -> dict[str, Any]:
            items: list[dict[str, Any]] = []
            cursors: set[str] = set()
            warnings: list[str] = []
            page_errors: list[dict[str, Any]] = []
            cursor: str | None = None
            last_page_cursor: str | None = None
            pages_scanned = 0
            pages_succeeded = 0
            last_ok = True
            hit_quota = False
            hit_timeout = False

            for page in range(10):
                if self.breaker.is_open():
                    hit_quota = True
                    last_ok = False
                    last_page_cursor = None
                    pages_scanned = page + 1
                    page_errors.append({"page": page + 1, "error_code": "breaker_open"})
                    if items or pages_succeeded > 0:
                        warnings.append("熔断器已开启，当前结果不完整")
                    break
                rem_page = deadline_mono - time.monotonic()
                if rem_page <= 0.0:
                    pages_scanned = page + 1
                    page_errors.append({"page": page + 1, "error_code": "upstream_timeout"})
                    warnings.append("检索超时，当前结果不完整")
                    hit_timeout = True
                    last_ok = False
                    last_page_cursor = None
                    break
                pages_scanned = page + 1
                page_params: dict[str, Any] = {
                    "query": search_query,
                    "date_from": start,
                    "date_to": end,
                    "sort": "relevance",
                    "limit": 50,
                    "type_ids": [TRANSCRIPT_TYPE_ID],
                    "include_snippets": False,
                }
                if cursor:
                    page_params["cursor"] = cursor
                try:
                    rem_q = _remaining_or_timeout(deadline_mono, label="AlphaEngine transcript queue")
                    rate_bucket, is_auto = self._resolve_rate_limit_bucket(caller_key)
                    async with self.limiter.acquire(rate_bucket, is_automation=is_auto, timeout_s=rem_q):
                        rem_up = _remaining_or_timeout(deadline_mono, label="AlphaEngine transcript page")
                        primary = await self._call_upstream_mcp("search_library", page_params, timeout_s=rem_up)
                except (asyncio.TimeoutError, httpx.TimeoutException):
                    hit_timeout = True
                    last_ok = False
                    last_page_cursor = None
                    page_errors.append({"page": page + 1, "error_code": "upstream_timeout"})
                    warnings.append("检索超时，当前结果不完整")
                    break
                except (httpx.HTTPError, OSError, ValueError) as exc:
                    last_ok = False
                    last_page_cursor = None
                    page_errors.append({"page": page + 1, "error_code": "upstream_transport_error"})
                    os_detail = _format_os_error_detail(exc) if isinstance(exc, OSError) else ""
                    if os_detail:
                        logger.warning(
                            "AlphaEngine transcript page %d transport error: %s %s",
                            page + 1,
                            type(exc).__name__,
                            os_detail,
                        )
                    else:
                        logger.warning(
                            "AlphaEngine transcript page %d transport error: %s",
                            page + 1,
                            type(exc).__name__,
                        )
                    if items or pages_succeeded > 0:
                        warnings.append("后续检索页失败，当前结果不完整")
                    break
                last_ok = bool(primary.get("ok"))
                if not last_ok:
                    last_page_cursor = None
                    err_code = str(primary.get("error_code") or "alphaengine_upstream_error")
                    if _is_quota_error(primary):
                        hit_quota = True
                        self.breaker.record_quota_failure(
                            str(primary.get("breaker_reason") or "rate_limited")
                        )
                    page_errors.append({"page": page + 1, "error_code": err_code})
                    if items or pages_succeeded > 0:
                        warnings.append("后续检索页失败，当前结果不完整")
                    break
                pages_succeeded += 1
                self.breaker.record_success()
                sc = ((primary.get("data") or {}).get("structuredContent") or {}) if isinstance(primary.get("data"), dict) else {}
                items.extend(sc.get("results") or [])
                nxt = sc.get("cursor")
                last_page_cursor = str(nxt) if isinstance(nxt, str) and nxt else None
                if not sc.get("has_more"):
                    break
                if not nxt or nxt in cursors or page == 9:
                    warnings.append("检索尚有后续页；请缩小日期窗口或通过 alphaengine cursor 继续检索")
                    break
                cursors.add(nxt)
                cursor = nxt

            coverage = _legacy_shared.build_transcript_coverage(
                pages_scanned=pages_scanned,
                pages_succeeded=pages_succeeded,
                records_scanned=len(items),
                last_ok=last_ok,
                warnings=warnings,
                page_errors=page_errors,
                query=search_query,
                date_from=start,
                date_to=end,
                cursor=cursor,
                last_page_cursor=last_page_cursor,
                type_id=TRANSCRIPT_TYPE_ID,
                limit=50,
            )
            warnings = list(coverage.get("warnings") or [])

            alt = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
            loose = re.compile(r"(?<![A-Za-z])(?:" + alt + r")(?![A-Za-z])", re.I)
            tight = re.compile(
                r"(?<![A-Za-z])(?:" + alt + r")\s*[-–:,(（]?\s*(?:[1-4]Q|Q[1-4]|FY|H[12]\b|20\d\d|\d{2}年|第|业绩|earnings)",
                re.I,
            )
            candidates: list[dict[str, Any]] = []
            seen: set[tuple[str, str]] = set()
            for item in items:
                if not isinstance(item, dict):
                    continue
                title = str(item.get("title") or "")
                key = (title, str(item.get("publish_time") or "")[:10])
                if key in seen or not _CALL_TITLE_RE.search(title) or not loose.search(title):
                    continue
                seen.add(key)
                raw_attr = item.get("source_attribution")
                source_attr = raw_attr.get("markdown") if isinstance(raw_attr, dict) else raw_attr
                candidates.append(
                    {
                        "doc_id": item.get("doc_id"),
                        "title": title,
                        "publish_time": item.get("publish_time"),
                        "kind": "broker_callback" if _CALLBACK_TITLE_RE.search(title) else "company_call",
                        "companies": item.get("companies"),
                        "source_attribution": source_attr,
                        "_tight": bool(tight.search(title)),
                    }
                )
            if any(c["_tight"] for c in candidates):
                candidates = [c for c in candidates if c["_tight"]]
            for c in candidates:
                c.pop("_tight", None)
            candidates.sort(key=lambda x: str(x.get("publish_time") or ""), reverse=True)
            selected = candidates[:limit]
            if selected:
                data_out: dict[str, Any] = {
                    "ok": True,
                    "source": "alphaengine",
                    "type_id": TRANSCRIPT_TYPE_ID,
                    "names_matched": names,
                    "coverage": coverage,
                    "transcripts": selected,
                    "read_with": _legacy_shared.TRANSCRIPT_READ_WITH,
                    "note": _legacy_shared.TRANSCRIPT_NOTE,
                }
                if page_errors:
                    data_out["page_errors"] = page_errors
                out: dict[str, Any] = {
                    "ok": True,
                    "status": "partial" if warnings else "ok",
                    "data": data_out,
                    "returned": len(selected),
                }
                if page_errors:
                    out["page_errors"] = page_errors
                _legacy_shared.classify_transcript_payload(
                    out,
                    coverage=coverage,
                    candidates=selected,
                    stale_cursor_reason=_ae_cache.cursor_unavailable_reason(out),
                    stale_cursor_note=_ae_cache.STALE_CURSOR_NOTE,
                )
                sources = _build_sources_from_alphaengine("transcript", data_out)
                if sources:
                    out["_sources"] = sources
                if plan.cacheable and not page_errors and not self.cache.sealed and self.lock_held:
                    saved = await self.cache.put(
                        cache_key=plan.cache_key,
                        base_key=plan.base_key,
                        op=_ae_cache.OP_TRANSCRIPT,
                        user_scope=plan.user_scope,
                        req_limit=plan.req_limit,
                        result_count=len(selected),
                        has_more=bool(warnings),
                        payload=out,
                        date_to=plan.date_to,
                    )
                    if saved is not None:
                        out["_bridge_cache"] = {
                            "status": "fresh" if plan.fresh else "miss",
                            "fetched_at": _ae_cache.iso_utc(saved[0]),
                            "age_seconds": 0.0,
                            "expires_at": _ae_cache.iso_utc(saved[1]),
                        }
                return out
            if last_ok:
                empty_out: dict[str, Any] = {
                    "ok": True,
                    "data": {
                        "ok": True,
                        "source": "alphaengine",
                        "names_tried": names,
                        "coverage": coverage,
                        "transcripts": [],
                    },
                }
                _legacy_shared.classify_transcript_payload(
                    empty_out,
                    coverage=coverage,
                    candidates=[],
                    stale_cursor_reason=_ae_cache.cursor_unavailable_reason(empty_out),
                    stale_cursor_note=_ae_cache.STALE_CURSOR_NOTE,
                )
                if plan.cacheable and not warnings and not self.cache.sealed and self.lock_held:
                    saved = await self.cache.put(
                        cache_key=plan.cache_key,
                        base_key=plan.base_key,
                        op=_ae_cache.OP_TRANSCRIPT,
                        user_scope=plan.user_scope,
                        req_limit=plan.req_limit,
                        result_count=0,
                        has_more=False,
                        payload=empty_out,
                        date_to=plan.date_to,
                    )
                    if saved is not None:
                        empty_out["_bridge_cache"] = {
                            "status": "fresh" if plan.fresh else "miss",
                            "fetched_at": _ae_cache.iso_utc(saved[0]),
                            "age_seconds": 0.0,
                            "expires_at": _ae_cache.iso_utc(saved[1]),
                        }
                return empty_out
            if plan.cacheable and (hit_quota or hit_timeout):
                stale_reason = "quota" if hit_quota else "upstream_timeout"
                stale = await self.cache.get_stale(
                    plan.cache_key,
                    legacy_cache_key=plan.legacy_cache_key,
                    stale_reason=stale_reason,
                )
                if stale is not None:
                    return self._build_stale_cache_response(
                        stale, stale_reason, op=_ae_cache.OP_TRANSCRIPT
                    )
            err_code_final = (
                "upstream_timeout"
                if hit_timeout
                else ("rate_limited" if hit_quota else (page_errors[-1]["error_code"] if page_errors else "alphaengine_upstream_error"))
            )
            fail_data: dict[str, Any] = {
                "ok": False,
                "source": "alphaengine",
                "reason": err_code_final,
                "names_tried": names,
                "coverage": coverage,
                "transcripts": [],
            }
            if page_errors:
                fail_data["page_errors"] = page_errors
            fail_out: dict[str, Any] = {
                "ok": False,
                "status": "timeout" if hit_timeout else ("rate_limited" if hit_quota else "error"),
                "error_code": err_code_final,
                "error": (
                    "AlphaEngine transcript timed out"
                    if hit_timeout
                    else ("AlphaEngine upstream rate limited; retry later." if hit_quota else "AlphaEngine transcript search failed.")
                ),
                "coverage": coverage,
                "data": fail_data,
            }
            if page_errors:
                fail_out["page_errors"] = page_errors
            if pages_succeeded > 0 and coverage.get("continuation_params"):
                fail_out["hint"] = (
                    "后续检索页失败，未能扫完全量；请将 coverage.continuation_params 交给 "
                    "research(route='alphaengine', operation='search_library', ...) 重试续查。"
                )
            return fail_out

        runner_task = asyncio.create_task(_execute_transcript_pages())
        self._singleflight_runners.add(runner_task)
        if sf_key:
            self._inflight_searches[sf_key] = runner_task
        try:
            res = await runner_task
        finally:
            self._singleflight_runners.discard(runner_task)
            if sf_key and self._inflight_searches.get(sf_key) is runner_task:
                self._inflight_searches.pop(sf_key, None)

        if self.lock_held:
            await self.query_logger.log(
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "op": "transcript",
                    "query": _ae_cache.normalize_search_query(search_query),
                    "ok": bool(res.get("ok")),
                    "cache": str((res.get("_bridge_cache") or {}).get("status") or ""),
                }
            )
        return self._attach_session_soft_reminder(
            res,
            operation=_ae_cache.OP_TRANSCRIPT,
            arguments=tr_args,
            caller_key=caller_key,
        )

    def empty_result(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        _ = arguments
        op = str(tool_name or "").strip().lower()
        out: dict[str, Any] = {
            "ok": True,
            "status": "empty",
            "results": [],
            "result_count": 0,
            "cursor": None,
            "has_more": False,
            "total_upstream": 0,
            "returned": 0,
            "warnings": [],
            "coverage": {"warnings": []},
            "retrieved_at": datetime.now(timezone.utc).isoformat(),
        }
        if op in ("read", "get_document", "read_document"):
            out["document"] = None
        return out

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        active_caps: frozenset[CapabilityId],
        caller_key: str = "anonymous",
    ) -> dict[str, Any]:
        if CapabilityId.ALPHAENGINE not in active_caps:
            return {
                "ok": False,
                "status": "capability_disabled",
                "error_code": "capability_disabled",
                "http_status": 403,
                "error": "Capability 'alphaengine' is disabled.",
            }
        if self._draining:
            return {
                "ok": False,
                "status": "draining",
                "error_code": "service_draining",
                "http_status": 503,
                "error": "AlphaEngine connector is draining for handoff.",
            }
        if self._recovery_failed:
            return {
                "ok": False,
                "status": "recovery_failed",
                "error_code": "wal_recovery_failed",
                "http_status": 503,
                "error": "AlphaEngine WAL recovery failed; connector is unavailable.",
            }
        if self._standby or not self.lock_held:
            return {
                "ok": False,
                "status": "standby",
                "error_code": "lock_not_acquired",
                "http_status": 503,
                "error": "AlphaEngine connector is in standby (lock_not_acquired).",
            }

        op = str(tool_name or "").strip()
        if op == "research":
            op = str(arguments.get("operation") or "search_library").strip() or "search_library"
        alias_map = {
            "search": "search_library",
            "query": "search_library",
            "read": "get_document",
            "read_document": "get_document",
            "get": "get_document",
            "filters": "list_filters",
            "status": "auth_status",
        }
        op = alias_map.get(op, op)
        if op not in ALPHAENGINE_OPERATIONS and op != "transcript":
            return {"ok": False, "status": "invalid_arguments", "error_code": "invalid_arguments", "error": f"Unknown alphaengine tool: {tool_name}"}

        self._inflight += 1
        try:
            default_t = DEFAULT_LONG_TIMEOUT_S if op in ("get_document", "transcript") else DEFAULT_SEARCH_TIMEOUT_S
            eff_timeout_s = _resolve_timeout_s(arguments, default_s=default_t, max_s=DEFAULT_LONG_TIMEOUT_S)
            deadline_mono = time.monotonic() + eff_timeout_s
            doc_first_open: bool | None = None
            meta_doc_id = ""

            rate_bucket, is_auto = self._resolve_rate_limit_bucket(caller_key)
            if op == "search_library":
                res = await self._run_search_library_cached(arguments, caller_key=caller_key, deadline_mono=deadline_mono)
            elif op == "transcript":
                res = await self._run_transcript(arguments, caller_key=caller_key, deadline_mono=deadline_mono)
            elif op == "list_filters":
                params = dict(arguments.get("params") or {})
                ftype = str(params.get("filter_type") or arguments.get("filter_type") or "categories").strip()
                if ftype not in VALID_FILTER_TYPES:
                    return {
                        "ok": False,
                        "status": "invalid_arguments",
                        "error_code": "invalid_arguments",
                        "error": f"Unsupported filter_type '{ftype}'; expected one of {list(VALID_FILTER_TYPES)}",
                    }
                if ftype == "companies" and not str(params.get("query") or "").strip():
                    return {"ok": False, "status": "invalid_arguments", "error_code": "invalid_arguments", "error": "list_filters(companies) requires params.query"}
                if ftype == "watchlist_stocks" and not str(params.get("group_id") or "").strip():
                    return {"ok": False, "status": "invalid_arguments", "error_code": "invalid_arguments", "error": "list_filters(watchlist_stocks) requires params.group_id"}
                params["filter_type"] = ftype
                rem_q = _remaining_or_timeout(deadline_mono, label="AlphaEngine list_filters queue")
                async with self.limiter.acquire(rate_bucket, is_automation=is_auto, timeout_s=rem_q):
                    rem_up = _remaining_or_timeout(deadline_mono, label="AlphaEngine list_filters")
                    res = await self._call_upstream_mcp("list_filters", params, timeout_s=rem_up)
            elif op in ("get_document", "get_document_info", "list_attachments"):
                params = dict(arguments.get("params") or {})
                doc_id = _legacy_shared.normalize_alphaengine_doc_id(
                    params.get("doc_id") or arguments.get("doc_id") or arguments.get("document")
                )
                if not doc_id:
                    return {"ok": False, "status": "invalid_arguments", "error_code": "invalid_arguments", "error": f"{op} requires doc_id or document"}
                params["doc_id"] = doc_id
                meta_doc_id = doc_id
                rem_q = _remaining_or_timeout(deadline_mono, label=f"AlphaEngine {op} queue")
                async with self.limiter.acquire(rate_bucket, is_automation=is_auto, timeout_s=rem_q):
                    rem_up = _remaining_or_timeout(deadline_mono, label=f"AlphaEngine {op}")
                    res = await self._call_upstream_mcp(op, params, timeout_s=rem_up)
                if op == "get_document" and res.get("ok"):
                    sc = ((res.get("data") or {}).get("structuredContent") or {}) if isinstance(res.get("data"), dict) else {}
                    chars = int(sc.get("returned_chars") or len(str(sc.get("text") or "")))
                    meta_doc_id = str((sc.get("metadata") or {}).get("doc_id") or doc_id).strip()
                    doc_first_open, _usage_snap = await self.cache.record_doc_read_and_publish(
                        meta_doc_id,
                        chars,
                        self.usage_file,
                    )
                    res["first_open"] = doc_first_open
            elif op == "get_recording_task":
                params = dict(arguments.get("params") or {})
                roadshow_id = str(params.get("roadshow_id") or arguments.get("roadshow_id") or "").strip()
                if not roadshow_id:
                    return {"ok": False, "status": "invalid_arguments", "error_code": "invalid_arguments", "error": "get_recording_task requires params.roadshow_id"}
                params["roadshow_id"] = roadshow_id
                rem_q = _remaining_or_timeout(deadline_mono, label="AlphaEngine get_recording_task queue")
                async with self.limiter.acquire(rate_bucket, is_automation=is_auto, timeout_s=rem_q):
                    rem_up = _remaining_or_timeout(deadline_mono, label="AlphaEngine get_recording_task")
                    res = await self._call_upstream_mcp(op, params, timeout_s=rem_up)
            elif op == "book_institution_meeting":
                caller_id = CURRENT_CALLER_IDENTITY.get()
                if caller_id is None or not caller_id.is_internal_or_admin:
                    return {
                        "ok": False,
                        "status": "forbidden",
                        "error_code": "forbidden",
                        "http_status": 403,
                        "error": "无权预约：仅内部调用者（admin / internal）允许预约机构会议。",
                    }
                params = dict(arguments.get("params") or {})
                for key in ("start_time", "topic", "link", "note", "dry_run", "force"):
                    if key in arguments and arguments[key] is not None:
                        params[key] = arguments[key]
                if "force" in params:
                    params["force"] = params["force"] is True
                missing = [k for k in ("start_time", "topic", "link") if not str(params.get(k) or "").strip()]
                if missing:
                    return {
                        "ok": False,
                        "status": "invalid_arguments",
                        "error_code": "invalid_arguments",
                        "error": f"book_institution_meeting requires {', '.join(missing)}",
                    }
                rem_q = _remaining_or_timeout(deadline_mono, label="AlphaEngine book_institution_meeting queue")
                async with self.limiter.acquire(rate_bucket, is_automation=is_auto, timeout_s=rem_q):
                    rem_up = _remaining_or_timeout(deadline_mono, label="AlphaEngine book_institution_meeting")
                    res = await self._call_upstream_mcp(op, params, timeout_s=rem_up)
            elif op == "list_recording_tasks":
                params = dict(arguments.get("params") or {})
                if arguments.get("query") and "query" not in params:
                    params["query"] = arguments["query"]
                if arguments.get("start") and "date_from" not in params:
                    params["date_from"] = arguments["start"]
                if arguments.get("end") and "date_to" not in params:
                    params["date_to"] = arguments["end"]
                if arguments.get("limit") is not None and "limit" not in params:
                    params["limit"] = max(1, min(100, int(arguments["limit"])))
                if arguments.get("own_reservations_only") is not None and "own_reservations_only" not in params:
                    params["own_reservations_only"] = bool(arguments["own_reservations_only"])
                rem_q = _remaining_or_timeout(deadline_mono, label="AlphaEngine list_recording_tasks queue")
                async with self.limiter.acquire(rate_bucket, is_automation=is_auto, timeout_s=rem_q):
                    rem_up = _remaining_or_timeout(deadline_mono, label="AlphaEngine list_recording_tasks")
                    res = await self._call_upstream_mcp(op, params, timeout_s=rem_up)
            else:
                # get_recording_status / auth_status
                params = dict(arguments.get("params") or {})
                if op == "auth_status" and arguments.get("read_only") is True:
                    params["read_only"] = True
                rem_q = _remaining_or_timeout(deadline_mono, label=f"AlphaEngine {op} queue")
                async with self.limiter.acquire(rate_bucket, is_automation=is_auto, timeout_s=rem_q):
                    rem_up = _remaining_or_timeout(deadline_mono, label=f"AlphaEngine {op}")
                    res = await self._call_upstream_mcp(op, params, timeout_s=rem_up)
                if op == "auth_status" and params.get("read_only") is True:
                    return res

            # Append canonical per-call JSONL usage ledger entry (shared with legacy bridge & usage report)
            cache_status = str((res.get("_bridge_cache") or {}).get("status") or "")
            is_upstream = cache_status not in ("hit", "coalesced", "stale", "circuit_open")
            pages_scanned: int | None = None
            if op == "transcript":
                tr_cov = (res.get("data") or {}).get("coverage") if isinstance(res.get("data"), dict) else None
                if (
                    isinstance(tr_cov, dict)
                    and isinstance(tr_cov.get("pages_scanned"), int)
                    and not isinstance(tr_cov.get("pages_scanned"), bool)
                ):
                    pages_scanned = tr_cov["pages_scanned"]
            usage_entry = _legacy_shared.build_alphaengine_usage_entry(
                operation=op,
                arguments=arguments,
                ok=bool(res.get("ok")),
                error_category=str(res.get("error_category") or res.get("error_code") or ""),
                count=_legacy_shared.extract_alphaengine_usage_count(op, res),
                caller=self._resolve_caller_identity(caller_key),
                cache=cache_status,
                upstream=is_upstream,
                pages_scanned=pages_scanned,
                breaker_open=(cache_status == "circuit_open"),
                first_open=doc_first_open if op == "get_document" else None,
                doc_id_override=meta_doc_id or None,
            )
            await self._append_usage_jsonl(usage_entry)
            return res
        except (asyncio.TimeoutError, httpx.TimeoutException):
            return {"ok": False, "status": "timeout", "error_code": "upstream_timeout", "error": f"AlphaEngine {op} timed out"}
        except Exception as exc:
            os_detail = _format_os_error_detail(exc) if isinstance(exc, OSError) else ""
            if os_detail:
                logger.warning(
                    "AlphaEngine call_tool error op=%s exc_type=%s %s",
                    op,
                    type(exc).__name__,
                    os_detail,
                )
            else:
                logger.warning(
                    "AlphaEngine call_tool error op=%s exc_type=%s",
                    op,
                    type(exc).__name__,
                )
            return {
                "ok": False,
                "status": "error",
                "error_code": "alphaengine_upstream_error",
                "error": f"AlphaEngine {op} failed ({type(exc).__name__}).",
            }
        finally:
            self._inflight = max(0, self._inflight - 1)


__all__ = [
    "ALPHAENGINE_OPERATIONS",
    "AlphaEngineConnector",
    "AlphaEngineLockBusyError",
    "AlphaEngineOwnerLock",
    "AlphaEngineStandbyError",
    "DEFAULT_ALPHAENGINE_UPSTREAM_URL",
    "FairConcurrencyLimiter",
    "VALID_FILTER_TYPES",
]
