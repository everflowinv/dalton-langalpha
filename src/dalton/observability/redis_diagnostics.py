"""Slim Redis write-path diagnostics & PG-elected server sampler for ops status/alerts.

Produces only the two JSON files consumed by ``scripts/dalton/ops/prod/export_ops_status.py``
(and ``GET /admin/diagnostics/redis``):
1. Per-worker rolling 5-minute window flushed off-loop to
   ``var/dalton/ops/redis_diag_worker_{pid}.json`` (counts, latency_5m, pools, loop_lag).
2. Cluster-wide single-leader Redis server snapshot (``stats.latest_fork_usec`` and
   ``slowlog`` entries ``id``/``start_time``/``duration_us``) elected via a single PG
   session advisory lock with epoch-fenced writes to ``var/dalton/ops/redis_diag_server.json``.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
import fcntl
import functools
import json
import logging
import os
from pathlib import Path
import socket
import time
from typing import Any, Optional
import uuid
import weakref

import psycopg
import redis.asyncio as redis_async
import redis.exceptions as redis_exceptions
from redis.asyncio.connection import BlockingConnectionPool, Connection

from src.dalton.settings import get_redis_diag_ops_dir, is_redis_diagnostics_enabled
from src.utils.concurrency import cancel_and_join

logger = logging.getLogger(__name__)

SLOW_WRITE_THRESHOLD_MS = 500.0
LARGE_PAYLOAD_ALERT_BYTES = 512 * 1024  # 512 KiB
WORKER_FLUSH_INTERVAL_S = 30.0
SERVER_SAMPLE_INTERVAL_S = 30.0
EDGE_FLUSH_MIN_INTERVAL_S = 1.0
EDGE_SERVER_SAMPLE_COOLDOWN_S = 60.0
SERVER_SAMPLE_REDIS_TIMEOUT_S = 1.0
WINDOW_SECONDS = 300.0
STALE_WORKER_SECONDS = 180.0
STALE_SERVER_SECONDS = SERVER_SAMPLE_INTERVAL_S * 3  # 90s

# Cluster alert thresholds (aligned with export_ops_status.py)
P2_RECOVERED_5M_THRESHOLD = 5
P2_POOL_UTILIZATION_THRESHOLD = 0.80
P2_LOOP_LAG_MS_THRESHOLD = 1500.0
P2_LATEST_FORK_USEC_THRESHOLD = 200_000
P2_SLOWLOG_US_THRESHOLD = 100_000  # 100 ms

LEADER_LOCK_NAME = "dalton:diag:redis_sampler_leader"
LEADER_LOCK_ACQUIRE_SQL = "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))"
LEADER_LOCK_RELEASE_SQL = "SELECT pg_advisory_unlock(hashtextextended(%s, 0))"
LEADER_LOCK_VERIFY_SQL = (
    "WITH k AS (SELECT hashtextextended(%s, 0) AS key) "
    "SELECT EXISTS ("
    "  SELECT 1 FROM pg_locks, k "
    "  WHERE locktype = 'advisory' "
    "    AND objsubid = 1 "
    "    AND pid = pg_backend_pid() "
    "    AND granted "
    "    AND classid::text::bigint = ((k.key >> 32) & 4294967295::bigint) "
    "    AND objid::text::bigint = (k.key & 4294967295::bigint)"
    ")"
)
SERVER_EPOCH_FILENAME = ".redis_diag_server.epoch.json"


def get_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def estimate_serialized_bytes(serialized: str | bytes | bytearray | None) -> int:
    """O(1) byte-length estimate without re-encoding strings."""
    if isinstance(serialized, (bytes, bytearray)):
        return len(serialized)
    if isinstance(serialized, str):
        return len(serialized) if serialized.isascii() else len(serialized) * 3
    return 0


@dataclass
class RedisOpTiming:
    """Per-operation timing accumulator stored in a task-local ``ContextVar``."""

    payload_bytes: int = 0
    pool_queue_ms: float = 0.0
    health_check_ms: float = 0.0
    wire_ms: float = 0.0
    started_monotonic: float = field(default_factory=time.monotonic)

    @property
    def acquire_ms(self) -> float:
        return self.pool_queue_ms + self.health_check_ms


_CURRENT_OP_TIMING: ContextVar[RedisOpTiming | None] = ContextVar(
    "_dalton_redis_op_timing", default=None
)
_POOL_QUEUE_START: ContextVar[float | None] = ContextVar(
    "_dalton_redis_pool_queue_start", default=None
)
_CURRENT_STREAM_PAYLOAD_BYTES: ContextVar[int] = ContextVar(
    "_dalton_redis_stream_payload_bytes", default=0
)
_ACTIVE_DIAG_TIMEOUT: ContextVar[asyncio.Timeout | None] = ContextVar(
    "_dalton_redis_active_timeout", default=None
)
_LAST_RECORDED_SPAN_EXC_REF: ContextVar[weakref.ReferenceType[BaseException] | None] = ContextVar(
    "_dalton_redis_last_span_exc_ref", default=None
)


def _mark_exc_recorded(exc: BaseException | None) -> None:
    if exc is None:
        return
    try:
        setattr(exc, "_dalton_redis_diag_recorded", True)
    except Exception:
        pass
    try:
        _LAST_RECORDED_SPAN_EXC_REF.set(weakref.ref(exc))
    except TypeError:
        pass


def _consume_recorded_exc(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    matched = False
    if getattr(exc, "_dalton_redis_diag_recorded", False):
        matched = True
        try:
            delattr(exc, "_dalton_redis_diag_recorded")
        except Exception:
            try:
                setattr(exc, "_dalton_redis_diag_recorded", False)
            except Exception:
                pass
    ref = _LAST_RECORDED_SPAN_EXC_REF.get()
    if ref is not None and ref() is exc:
        matched = True
        _LAST_RECORDED_SPAN_EXC_REF.set(None)
    return matched


@asynccontextmanager
async def diag_timeout(delay: float) -> AsyncIterator[None]:
    """``asyncio.timeout`` wrapper so inner ``redis_op_span`` classifies outer timeout cancellations."""
    cm = asyncio.timeout(delay)
    if not is_redis_diagnostics_enabled():
        async with cm:
            yield
        return
    tok = _ACTIVE_DIAG_TIMEOUT.set(cm)
    try:
        async with cm:
            yield
    finally:
        _ACTIVE_DIAG_TIMEOUT.reset(tok)


def _add_timing_ms(attr: str, ms: float) -> None:
    timing = _CURRENT_OP_TIMING.get()
    if timing is not None and ms > 0.0:
        setattr(timing, attr, getattr(timing, attr) + ms)


class InstrumentedAsyncConnection(Connection):
    """``redis.asyncio.Connection`` subclass splitting handshake/PING from pure wire I/O."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._in_health_check: bool = False
        self._in_wire_read: bool = False
        self._disconnect_ms_in_read: float = 0.0

    async def disconnect(self, nowait: bool = False, **kwargs: Any) -> Any:
        if not self._in_wire_read:
            return await super().disconnect(nowait=nowait, **kwargs)
        d0 = time.monotonic()
        try:
            return await super().disconnect(nowait=nowait, **kwargs)
        finally:
            self._disconnect_ms_in_read += (time.monotonic() - d0) * 1000.0

    async def connect_check_health(
        self,
        check_health: bool = True,
        retry_socket_connect: bool = True,
    ) -> Any:
        if self.is_connected:
            return await super().connect_check_health(
                check_health=check_health,
                retry_socket_connect=retry_socket_connect,
            )
        prev = self._in_health_check
        self._in_health_check = True
        t0 = time.monotonic()
        try:
            return await super().connect_check_health(
                check_health=check_health,
                retry_socket_connect=retry_socket_connect,
            )
        finally:
            self._in_health_check = prev
            if not prev:
                _add_timing_ms("health_check_ms", (time.monotonic() - t0) * 1000.0)

    async def check_health(self) -> Any:
        if not (
            self.health_check_interval
            and asyncio.get_running_loop().time() > self.next_health_check
        ):
            return None
        prev = self._in_health_check
        self._in_health_check = True
        t0 = time.monotonic()
        try:
            return await super().check_health()
        finally:
            self._in_health_check = prev
            if not prev:
                _add_timing_ms("health_check_ms", (time.monotonic() - t0) * 1000.0)

    async def send_packed_command(
        self,
        command: bytes | str | Iterable[bytes],
        check_health: bool = True,
    ) -> None:
        if self.socket_timeout:
            await super().send_packed_command(command, check_health=check_health)
            return
        if not self.is_connected:
            await self.connect_check_health(check_health=False)
        if check_health:
            await self.check_health()
        try:
            if isinstance(command, str):
                command = command.encode()
            if isinstance(command, bytes):
                command = [command]
            await self._send_packed_command(command)
        except OSError as e:
            await self.disconnect(nowait=True)
            err_no, errmsg = ("UNKNOWN", e.args[0]) if len(e.args) == 1 else (e.args[0], e.args[1])
            raise redis_exceptions.ConnectionError(
                f"Error {err_no} while writing to socket. {errmsg}."
            ) from e
        except BaseException:
            await self.disconnect(nowait=True)
            raise

    async def _send_packed_command(self, command: Iterable[bytes]) -> None:
        if self._in_health_check:
            await super()._send_packed_command(command)
            return
        t0 = time.monotonic()
        try:
            await super()._send_packed_command(command)
        finally:
            _add_timing_ms("wire_ms", (time.monotonic() - t0) * 1000.0)

    async def read_response(
        self,
        disable_decoding: bool = False,
        timeout: Optional[float] = None,
        *,
        disconnect_on_error: bool = True,
        push_request: Optional[bool] = False,
    ) -> Any:
        if self._in_health_check:
            return await super().read_response(
                disable_decoding=disable_decoding,
                timeout=timeout,
                disconnect_on_error=disconnect_on_error,
                push_request=push_request,
            )
        prev_in_read = self._in_wire_read
        prev_disc_ms = self._disconnect_ms_in_read
        self._in_wire_read = True
        self._disconnect_ms_in_read = 0.0
        t0 = time.monotonic()
        try:
            return await super().read_response(
                disable_decoding=disable_decoding,
                timeout=timeout,
                disconnect_on_error=disconnect_on_error,
                push_request=push_request,
            )
        finally:
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            disc_ms = self._disconnect_ms_in_read
            self._in_wire_read = prev_in_read
            self._disconnect_ms_in_read = prev_disc_ms
            _add_timing_ms("wire_ms", max(0.0, elapsed_ms - disc_ms))


class InstrumentedBlockingConnectionPool(BlockingConnectionPool):
    """``BlockingConnectionPool`` subclass timing slot-queue wait."""

    async def get_connection(self, *args: Any, **kwargs: Any) -> Any:
        token = _POOL_QUEUE_START.set(time.monotonic())
        try:
            return await super().get_connection(*args, **kwargs)
        except BaseException:
            pending_start = _POOL_QUEUE_START.get()
            if pending_start is not None:
                _POOL_QUEUE_START.set(None)
                _add_timing_ms("pool_queue_ms", (time.monotonic() - pending_start) * 1000.0)
            raise
        finally:
            _POOL_QUEUE_START.reset(token)

    async def ensure_connection(self, connection: Any) -> Any:
        pending_start = _POOL_QUEUE_START.get()
        if pending_start is not None:
            _POOL_QUEUE_START.set(None)
            _add_timing_ms("pool_queue_ms", (time.monotonic() - pending_start) * 1000.0)
        return await super().ensure_connection(connection)


def create_cache_connection_pool(
    url: str,
    *,
    fallback_pool_cls: type[BlockingConnectionPool] = BlockingConnectionPool,
    **kwargs: Any,
) -> BlockingConnectionPool:
    """Create the Redis cache pool, instrumented when diagnostics are enabled."""
    if is_redis_diagnostics_enabled():
        pool_kwargs = dict(kwargs)
        pool_kwargs.setdefault("connection_class", InstrumentedAsyncConnection)
        return InstrumentedBlockingConnectionPool.from_url(url, **pool_kwargs)
    return fallback_pool_cls.from_url(url, **kwargs)


def _snapshot_single_pool(pool: Any) -> dict[str, Any]:
    if pool is None:
        return {"in_use": 0, "available": 0, "max": 0, "utilization": 0.0}
    try:
        in_use = len(getattr(pool, "_in_use_connections", ()) or ())
        avail = len(getattr(pool, "_available_connections", ()) or ())
        max_conn = int(getattr(pool, "max_connections", 0) or 0)
        util = (in_use / max_conn) if max_conn > 0 else 0.0
        return {
            "in_use": in_use,
            "available": avail,
            "max": max_conn,
            "utilization": round(util, 4),
        }
    except Exception:
        return {"in_use": 0, "available": 0, "max": 0, "utilization": 0.0}


def _snapshot_all_pools() -> dict[str, dict[str, Any]]:
    pools: dict[str, dict[str, Any]] = {}
    try:
        from src.observability.redis_pool_callbacks import _live_pools

        for label, pool in _live_pools():
            pools[label] = _snapshot_single_pool(pool)
    except Exception:
        pass
    return pools


def _snapshot_loop_lag() -> dict[str, Any]:
    try:
        from src.observability.loop_lag import EventLoopLagMonitor

        inst = EventLoopLagMonitor._instance
        if inst is not None:
            return inst.snapshot_recent_lag()
    except Exception:
        pass
    return {
        "max_5s_ms": 0.0,
        "max_60s_ms": 0.0,
        "over_300ms_count_60s": 0,
        "last_heartbeat_age_ms": 0.0,
    }


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        tmp_path.write_text(rendered, encoding="utf-8")
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


def _read_json_epoch(path: Path) -> int:
    if not path.is_file():
        return 0
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, Mapping):
            val = int(loaded.get("leader_epoch", 0) or 0)
            return val if val > 0 else 0
    except Exception:
        pass
    return 0


def _claim_leader_epoch(ops_dir: Path, worker_id: str) -> int:
    """Atomically advance and persist the monotonic leader epoch under an exclusive file lock."""
    ops_dir.mkdir(parents=True, exist_ok=True)
    server_path = ops_dir / "redis_diag_server.json"
    epoch_path = ops_dir / SERVER_EPOCH_FILENAME
    lock_path = ops_dir / "redis_diag_server.json.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            next_epoch = max(_read_json_epoch(epoch_path), _read_json_epoch(server_path)) + 1
            _atomic_write_json(
                epoch_path,
                {
                    "leader_epoch": next_epoch,
                    "leader_worker_id": worker_id,
                    "claimed_at": datetime.now(UTC).isoformat(),
                },
            )
            return next_epoch
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _read_current_leader_epoch(ops_dir: Path) -> int:
    if not ops_dir.is_dir():
        return 0
    server_path = ops_dir / "redis_diag_server.json"
    epoch_path = ops_dir / SERVER_EPOCH_FILENAME
    lock_path = ops_dir / "redis_diag_server.json.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_SH)
        try:
            return max(_read_json_epoch(epoch_path), _read_json_epoch(server_path))
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _fenced_write_server_snapshot(
    path: Path,
    payload: Mapping[str, Any],
    *,
    expected_epoch: int,
) -> bool:
    """Publish ``redis_diag_server.json`` only if ``expected_epoch`` is still current."""
    if expected_epoch <= 0:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    epoch_path = path.with_name(SERVER_EPOCH_FILENAME)
    lock_path = path.with_name(f"{path.name}.lock")
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            current = max(_read_json_epoch(epoch_path), _read_json_epoch(path))
            if current > 0 and expected_epoch != current:
                return False
            _atomic_write_json(path, payload)
            return True
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _is_timeout_error(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, redis_exceptions.TimeoutError)):
        return True
    text = str(exc).lower()
    return "timeout" in text or "timed out" in text


@dataclass(frozen=True)
class _WindowSample:
    ts_monotonic: float
    kind: str  # "op" | "recovery" | "transport_lost" | "error"
    total_ms: float = 0.0
    pool_queue_ms: float = 0.0
    health_check_ms: float = 0.0
    wire_ms: float = 0.0
    payload_bytes: int = 0
    is_slow: bool = False
    is_timeout: bool = False
    is_large_payload: bool = False


class WorkerDiagnosticsRecorder:
    """Per-worker in-memory 5-minute window producing ``redis_diag_worker_{pid}.json``."""

    def __init__(
        self,
        *,
        worker_id: str | None = None,
        pid: int | None = None,
        window_seconds: float = WINDOW_SECONDS,
    ) -> None:
        self.pid = os.getpid() if pid is None else int(pid)
        self.worker_id = worker_id or f"{socket.gethostname()}:{self.pid}"
        self.window_seconds = float(window_seconds)
        self._samples: deque[_WindowSample] = deque(maxlen=8192)
        self.transport_lost_total: int = 0
        self.active_subagent_streams: int = 0
        self._last_transport_lost_at: str | None = None
        self._edge_callback: Callable[[str], None] | None = None

    def set_edge_callback(self, callback: Callable[[str], None] | None) -> None:
        self._edge_callback = callback

    def _prune(self, now: float) -> None:
        if not self._samples:
            return
        cutoff = now - self.window_seconds
        while self._samples and self._samples[0].ts_monotonic < cutoff:
            self._samples.popleft()

    def _emit_edge(self, reason: str) -> None:
        cb = self._edge_callback
        if cb is not None:
            try:
                cb(reason)
            except Exception:
                pass

    def record_op(
        self,
        timing: RedisOpTiming,
        *,
        total_ms: float,
        exc: BaseException | None = None,
        now_monotonic: float | None = None,
    ) -> None:
        is_slow = total_ms >= SLOW_WRITE_THRESHOLD_MS
        is_error = exc is not None
        is_large = timing.payload_bytes >= LARGE_PAYLOAD_ALERT_BYTES
        if not (is_slow or is_error or is_large):
            return

        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        self._prune(now)
        is_timeout = _is_timeout_error(exc)
        self._samples.append(
            _WindowSample(
                ts_monotonic=now,
                kind="op",
                total_ms=total_ms,
                pool_queue_ms=timing.pool_queue_ms,
                health_check_ms=timing.health_check_ms,
                wire_ms=timing.wire_ms,
                payload_bytes=timing.payload_bytes,
                is_slow=is_slow,
                is_timeout=is_timeout,
                is_large_payload=is_large,
            )
        )
        if is_timeout:
            self._emit_edge("timeout")

    def record_recovery(
        self,
        *,
        payload_bytes: int = 0,
        now_monotonic: float | None = None,
    ) -> None:
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        self._prune(now)
        self._samples.append(
            _WindowSample(
                ts_monotonic=now,
                kind="recovery",
                payload_bytes=int(payload_bytes),
                is_large_payload=payload_bytes >= LARGE_PAYLOAD_ALERT_BYTES,
            )
        )

    def record_transport_lost(
        self,
        *,
        payload_bytes: int = 0,
        exc: BaseException | None = None,
        phase: str = "",
        now_monotonic: float | None = None,
    ) -> None:
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        self._prune(now)
        self.transport_lost_total += 1
        self._last_transport_lost_at = datetime.now(UTC).isoformat()
        is_to = _is_timeout_error(exc) or (phase == "timeout")
        self._samples.append(
            _WindowSample(
                ts_monotonic=now,
                kind="transport_lost",
                payload_bytes=int(payload_bytes),
                is_timeout=is_to,
                is_large_payload=payload_bytes >= LARGE_PAYLOAD_ALERT_BYTES,
            )
        )
        self._emit_edge("transport_lost")

    def record_error(
        self,
        exc: BaseException,
        *,
        now_monotonic: float | None = None,
    ) -> None:
        if _consume_recorded_exc(exc) or not _is_timeout_error(exc):
            return
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        self._prune(now)
        self._samples.append(
            _WindowSample(ts_monotonic=now, kind="error", is_timeout=True)
        )
        self._emit_edge("timeout")

    def build_snapshot(
        self,
        *,
        now_monotonic: float | None = None,
        now_utc: datetime | None = None,
        pools_override: dict[str, dict[str, Any]] | None = None,
        loop_lag_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        self._prune(now)
        ts = (now_utc or datetime.now(UTC)).astimezone(UTC)

        slow_writes_5m = 0
        timeout_errors_5m = 0
        recovered_writes_5m = 0
        transport_lost_5m = 0
        large_payloads_5m = 0
        max_total_ms = 0.0
        max_pool_queue_ms = 0.0
        max_health_check_ms = 0.0
        max_acquire_ms = 0.0
        max_wire_ms = 0.0
        max_payload_bytes = 0

        for s in tuple(self._samples):
            if s.kind == "op":
                if s.is_slow:
                    slow_writes_5m += 1
                if s.is_timeout:
                    timeout_errors_5m += 1
            elif s.kind == "recovery":
                recovered_writes_5m += 1
            elif s.kind == "transport_lost":
                transport_lost_5m += 1
                if s.is_timeout:
                    timeout_errors_5m += 1
            elif s.kind == "error" and s.is_timeout:
                timeout_errors_5m += 1
            if s.is_large_payload:
                large_payloads_5m += 1
            if s.total_ms > max_total_ms:
                max_total_ms = s.total_ms
            if s.pool_queue_ms > max_pool_queue_ms:
                max_pool_queue_ms = s.pool_queue_ms
            if s.health_check_ms > max_health_check_ms:
                max_health_check_ms = s.health_check_ms
            acq = s.pool_queue_ms + s.health_check_ms
            if acq > max_acquire_ms:
                max_acquire_ms = acq
            if s.wire_ms > max_wire_ms:
                max_wire_ms = s.wire_ms
            if s.payload_bytes > max_payload_bytes:
                max_payload_bytes = s.payload_bytes

        pools = pools_override if pools_override is not None else _snapshot_all_pools()
        loop_lag = loop_lag_override if loop_lag_override is not None else _snapshot_loop_lag()
        return {
            "schema_version": 1,
            "worker_id": self.worker_id,
            "pid": self.pid,
            "updated_at": ts.isoformat(),
            "counts": {
                "slow_writes_5m": slow_writes_5m,
                "timeout_errors_5m": timeout_errors_5m,
                "recovered_writes_5m": recovered_writes_5m,
                "transport_lost_5m": transport_lost_5m,
                "transport_lost_total": self.transport_lost_total,
                "large_payloads_5m": large_payloads_5m,
                "active_subagent_streams": self.active_subagent_streams,
            },
            "last_transport_lost_at": self._last_transport_lost_at,
            "latency_5m": {
                "max_total_ms": round(max_total_ms, 2),
                "max_pool_queue_ms": round(max_pool_queue_ms, 2),
                "max_health_check_ms": round(max_health_check_ms, 2),
                "max_acquire_ms": round(max_acquire_ms, 2),
                "max_wire_ms": round(max_wire_ms, 2),
                "max_payload_bytes": int(max_payload_bytes),
            },
            "pools": pools,
            "loop_lag": loop_lag,
        }

    async def flush_to_file_async(
        self,
        ops_dir: Path | None = None,
        *,
        now_utc: datetime | None = None,
    ) -> Path:
        target_dir = ops_dir if ops_dir is not None else get_redis_diag_ops_dir()
        path = target_dir / f"redis_diag_worker_{self.pid}.json"
        snapshot = self.build_snapshot(now_utc=now_utc)
        await asyncio.to_thread(_atomic_write_json, path, snapshot)
        return path


_DEFAULT_RECORDER: WorkerDiagnosticsRecorder | None = None


def get_worker_diagnostics_recorder() -> WorkerDiagnosticsRecorder:
    global _DEFAULT_RECORDER
    if _DEFAULT_RECORDER is None:
        _DEFAULT_RECORDER = WorkerDiagnosticsRecorder()
    return _DEFAULT_RECORDER


def reset_worker_diagnostics_recorder_for_tests() -> WorkerDiagnosticsRecorder:
    global _DEFAULT_RECORDER
    _DEFAULT_RECORDER = WorkerDiagnosticsRecorder()
    return _DEFAULT_RECORDER


@contextmanager
def redis_op_span(
    *,
    payload: str | bytes | bytearray | None = None,
    payload_bytes: int | None = None,
    recorder: WorkerDiagnosticsRecorder | None = None,
) -> Iterator[RedisOpTiming | None]:
    """Measure one Redis write across pool queue, health check, and wire I/O."""
    if not is_redis_diagnostics_enabled():
        yield None
        return

    resolved_bytes = (
        max(0, int(payload_bytes))
        if payload_bytes is not None
        else estimate_serialized_bytes(payload)
    )
    timing = RedisOpTiming(payload_bytes=resolved_bytes)
    token = _CURRENT_OP_TIMING.set(timing)
    caught: BaseException | None = None
    try:
        yield timing
    except BaseException as exc:
        caught = exc
        raise
    finally:
        _CURRENT_OP_TIMING.reset(token)
        total_ms = (time.monotonic() - timing.started_monotonic) * 1000.0
        effective_exc = caught
        if isinstance(caught, asyncio.CancelledError):
            active_to = _ACTIVE_DIAG_TIMEOUT.get()
            if active_to is not None and active_to.expired():
                effective_exc = TimeoutError("outer attempt timeout expired")
        try:
            rec = recorder or get_worker_diagnostics_recorder()
            rec.record_op(timing, total_ms=total_ms, exc=effective_exc)
            if caught is not None:
                _mark_exc_recorded(caught)
                if effective_exc is not None and effective_exc is not caught:
                    _mark_exc_recorded(effective_exc)
        except Exception:
            pass


@contextmanager
def redis_event_buffer_span(
    payload: bytes,
    record: bytes | None,
) -> Iterator[RedisOpTiming | None]:
    """Thin upstream helper for ``RedisCacheClient.pipelined_event_buffer``."""
    if not is_redis_diagnostics_enabled():
        yield None
        return
    total_bytes = len(payload) + (len(record) if record is not None else 0)
    tok = _CURRENT_STREAM_PAYLOAD_BYTES.set(total_bytes)
    try:
        with redis_op_span(payload_bytes=total_bytes) as timing:
            yield timing
    finally:
        _CURRENT_STREAM_PAYLOAD_BYTES.reset(tok)


@contextmanager
def redis_v2_xadd_span(
    payload_bytes: int,
    *,
    attempt: int = 1,
) -> Iterator[RedisOpTiming | None]:
    """Thin upstream helper for subagent v2 XADD latency and retry recovery."""
    if not is_redis_diagnostics_enabled():
        yield None
        return
    succeeded = False
    with redis_op_span(payload_bytes=payload_bytes) as timing:
        yield timing
        succeeded = True
    if succeeded and attempt > 1:
        record_stream_recovery(payload_bytes=payload_bytes)


def record_stream_recovery(*, payload_bytes: int | None = None) -> None:
    if not is_redis_diagnostics_enabled():
        return
    try:
        resolved = (
            int(payload_bytes)
            if payload_bytes is not None
            else int(_CURRENT_STREAM_PAYLOAD_BYTES.get() or 0)
        )
        get_worker_diagnostics_recorder().record_recovery(payload_bytes=resolved)
    except Exception:
        pass


def observe_stream_append(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Thin decorator for ``stream_append_with_retry`` tracking payload size & fatal transport_lost."""

    @functools.wraps(fn)
    async def _wrapped(
        cache: Any,
        stream_key: str,
        *,
        event_id: int,
        max_size: int,
        stream_event: str | bytes,
        stream_record: str | bytes | None = None,
        label: str = "",
    ) -> Any:
        if not is_redis_diagnostics_enabled():
            return await fn(
                cache,
                stream_key,
                event_id=event_id,
                max_size=max_size,
                stream_event=stream_event,
                stream_record=stream_record,
                label=label,
            )
        est_bytes = estimate_serialized_bytes(stream_event) + (
            0 if stream_record is None else estimate_serialized_bytes(stream_record)
        )
        tok = _CURRENT_STREAM_PAYLOAD_BYTES.set(est_bytes)
        try:
            return await fn(
                cache,
                stream_key,
                event_id=event_id,
                max_size=max_size,
                stream_event=stream_event,
                stream_record=stream_record,
                label=label,
            )
        except Exception as exc:
            actual_bytes = int(_CURRENT_STREAM_PAYLOAD_BYTES.get() or est_bytes)
            record_stream_transport_lost(
                payload_bytes=actual_bytes,
                exc=exc,
                phase="stream_append",
            )
            raise
        finally:
            _CURRENT_STREAM_PAYLOAD_BYTES.reset(tok)

    return _wrapped


def observe_subagent_spill(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Thin decorator tracking active subagent stream spill concurrency on this worker."""

    @functools.wraps(fn)
    async def _wrapped(*args: Any, **kwargs: Any) -> Any:
        if not is_redis_diagnostics_enabled():
            return await fn(*args, **kwargs)
        rec = get_worker_diagnostics_recorder()
        rec.active_subagent_streams += 1
        try:
            return await fn(*args, **kwargs)
        finally:
            rec.active_subagent_streams = max(0, rec.active_subagent_streams - 1)

    return _wrapped


def record_subagent_spill_lost(
    *,
    phase: str,
    exc: BaseException | None = None,
) -> None:
    """Thin upstream helper for ``_open_spill_circuit`` recording v2/timeout circuit opens."""
    if not is_redis_diagnostics_enabled():
        return
    if phase not in ("v2_pipeline", "timeout", "exception"):
        return
    record_stream_transport_lost(exc=exc, phase=phase)


def record_stream_transport_lost(
    *,
    payload_bytes: int = 0,
    exc: BaseException | None = None,
    phase: str = "",
) -> None:
    if not is_redis_diagnostics_enabled():
        return
    try:
        get_worker_diagnostics_recorder().record_transport_lost(
            payload_bytes=payload_bytes,
            exc=exc,
            phase=phase,
        )
    except Exception:
        pass


def record_redis_error(exc: BaseException) -> None:
    if not is_redis_diagnostics_enabled():
        return
    try:
        get_worker_diagnostics_recorder().record_error(exc)
    except Exception:
        pass


def _parse_slowlog_entries(entries: Any) -> list[dict[str, int]]:
    """Extract only the fields read by ``export_ops_status.py`` (id, start_time, duration_us)."""
    parsed: list[dict[str, int]] = []
    if not isinstance(entries, (list, tuple)):
        return parsed
    for item in entries[:5]:
        try:
            if isinstance(item, Mapping):
                parsed.append(
                    {
                        "id": int(item.get("id", 0)),
                        "start_time": int(item.get("start_time", 0)),
                        "duration_us": int(item.get("duration", 0)),
                    }
                )
            elif isinstance(item, (list, tuple)) and len(item) >= 3:
                parsed.append(
                    {
                        "id": int(item[0]),
                        "start_time": int(item[1]),
                        "duration_us": int(item[2]),
                    }
                )
        except Exception:
            continue
    return parsed


class RedisDiagnosticsLeaderSampler:
    """Single-leader Redis server sampler backed by one dedicated PG session advisory lock."""

    def __init__(
        self,
        *,
        worker_id: str | None = None,
        ops_dir: Path | None = None,
        pg_dsn: str | None = None,
        pg_connect_fn: Callable[[], Any] | None = None,
        redis_url: str | None = None,
        redis_client_getter: Callable[[], Any] | None = None,
        redis_sample_timeout_s: float = SERVER_SAMPLE_REDIS_TIMEOUT_S,
        lock_name: str = LEADER_LOCK_NAME,
    ) -> None:
        self.worker_id = worker_id or get_worker_id()
        self._ops_dir = ops_dir
        self._pg_dsn = pg_dsn
        self._pg_connect_fn = pg_connect_fn
        self._redis_url = redis_url
        self._redis_client_getter = redis_client_getter
        self._redis_sample_timeout_s = float(redis_sample_timeout_s)
        self._lock_name = lock_name
        self._lock_conn: Any = None
        self._is_leader: bool = False
        self._leader_epoch: int = 0
        self._diag_redis: Any = None
        self._pg_connect_failed_logged: bool = False

    @property
    def is_leader(self) -> bool:
        return self._is_leader

    @property
    def leader_epoch(self) -> int:
        return self._leader_epoch

    def _is_eligible_for_leadership(self) -> bool:
        if self._redis_client_getter is not None or self._redis_url:
            return True
        try:
            from src.utils.cache.redis_cache import get_cache_client

            return bool(getattr(get_cache_client(), "enabled", False))
        except Exception:
            return False

    def _resolve_ops_dir(self) -> Path:
        return self._ops_dir if self._ops_dir is not None else get_redis_diag_ops_dir()

    async def _open_lock_connection(self) -> Any:
        if self._pg_connect_fn is not None:
            return await self._pg_connect_fn()
        if self._pg_dsn:
            from src.server.database.pool import _CONNECTION_KWARGS

            return await psycopg.AsyncConnection.connect(
                self._pg_dsn,
                autocommit=True,
                prepare_threshold=None,
                **_CONNECTION_KWARGS,
            )
        from src.server.database.pool import open_session_connection

        return await open_session_connection()

    async def _close_diag_redis(self) -> None:
        client, self._diag_redis = self._diag_redis, None
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass

    async def _drop_lock_connection(self, *, unlock: bool = False) -> None:
        conn, self._lock_conn = self._lock_conn, None
        was_leader, self._is_leader = self._is_leader, False
        self._leader_epoch = 0
        await self._close_diag_redis()
        if conn is None or bool(getattr(conn, "closed", False)):
            return
        if unlock and was_leader:
            try:
                async with conn.cursor() as cur:
                    await cur.execute(LEADER_LOCK_RELEASE_SQL, (self._lock_name,))
                    await cur.fetchone()
            except Exception:
                pass
        try:
            await conn.close()
        except Exception:
            pass

    async def verify_leader_alive(self) -> bool:
        conn = self._lock_conn
        if (
            not self._is_leader
            or self._leader_epoch <= 0
            or conn is None
            or bool(getattr(conn, "closed", False))
        ):
            self._is_leader = False
            self._leader_epoch = 0
            return False
        try:
            async with conn.cursor() as cur:
                await cur.execute(LEADER_LOCK_VERIFY_SQL, (self._lock_name,))
                row = await cur.fetchone()
                held = bool(
                    next(iter(row.values()), False) if isinstance(row, Mapping) else row[0]
                ) if row is not None else False
                if not held:
                    await self._drop_lock_connection(unlock=False)
                    return False
        except Exception:
            await self._drop_lock_connection(unlock=False)
            return False

        current_epoch = await asyncio.to_thread(_read_current_leader_epoch, self._resolve_ops_dir())
        if current_epoch > 0 and current_epoch != self._leader_epoch:
            await self._drop_lock_connection(unlock=False)
            return False
        return True

    async def ensure_leadership(self) -> bool:
        if not self._is_eligible_for_leadership():
            if self._is_leader or self._lock_conn is not None:
                await self._drop_lock_connection(unlock=True)
            return False

        if self._is_leader and await self.verify_leader_alive():
            return True

        if self._lock_conn is None or bool(getattr(self._lock_conn, "closed", False)):
            try:
                self._lock_conn = await self._open_lock_connection()
                if self._pg_connect_failed_logged:
                    logger.info("[redis-diag] dedicated PG lock connection recovered")
                    self._pg_connect_failed_logged = False
            except Exception as exc:
                if not self._pg_connect_failed_logged:
                    logger.warning(
                        "[redis-diag] failed to open dedicated PG lock connection: %s: %s",
                        type(exc).__name__,
                        exc,
                    )
                    self._pg_connect_failed_logged = True
                self._lock_conn = None
                self._is_leader = False
                self._leader_epoch = 0
                return False

        try:
            async with self._lock_conn.cursor() as cur:
                await cur.execute(LEADER_LOCK_ACQUIRE_SQL, (self._lock_name,))
                row = await cur.fetchone()
            acquired = bool(
                next(iter(row.values()), False) if isinstance(row, Mapping) else row[0]
            ) if row is not None else False
            if not acquired:
                self._is_leader = False
                self._leader_epoch = 0
                return False
            epoch = await asyncio.to_thread(
                _claim_leader_epoch,
                self._resolve_ops_dir(),
                self.worker_id,
            )
            self._is_leader = True
            self._leader_epoch = epoch
            return True
        except Exception as exc:
            logger.warning("[redis-diag] PG leader advisory lock check failed: %s", exc)
            await self._drop_lock_connection(unlock=False)
            return False

    def _resolve_diagnostic_redis_url(self) -> str | None:
        if self._redis_url:
            return self._redis_url
        try:
            from src.utils.cache.redis_cache import get_cache_client

            cache = get_cache_client()
            if not getattr(cache, "enabled", False):
                return None
            cache_url = getattr(cache, "url", None)
            if cache_url:
                return str(cache_url)
        except Exception:
            pass
        try:
            from src.config.settings import get_nested_config, is_redis_cache_enabled

            cache_enabled_env = os.getenv("REDIS_CACHE_ENABLED", "true").lower() in (
                "true",
                "1",
                "yes",
            )
            if not (is_redis_cache_enabled() and cache_enabled_env):
                return None
            cfg_url = get_nested_config("redis.url")
            if cfg_url:
                return str(cfg_url)
        except Exception:
            pass
        return os.getenv("REDIS_URL", "redis://localhost:6379/0")

    def _get_diagnostic_redis_client(self) -> Any:
        if self._redis_client_getter is not None:
            return self._redis_client_getter()
        if self._diag_redis is not None:
            return self._diag_redis
        url = self._resolve_diagnostic_redis_url()
        if not url:
            return None
        self._diag_redis = redis_async.Redis.from_url(
            url,
            max_connections=1,
            socket_timeout=self._redis_sample_timeout_s,
            socket_connect_timeout=self._redis_sample_timeout_s,
            decode_responses=False,
            health_check_interval=0,
        )
        return self._diag_redis

    async def _collect_redis_server_metrics(self, client: Any) -> dict[str, Any]:
        async with asyncio.timeout(self._redis_sample_timeout_s):
            stats = await client.info("stats")
            try:
                raw_slowlog = await client.execute_command("SLOWLOG", "GET", 5)
            except Exception:
                raw_slowlog = []

        return {
            "stats": {
                "latest_fork_usec": int((stats or {}).get("latest_fork_usec", 0) or 0),
            },
            "slowlog": _parse_slowlog_entries(raw_slowlog),
        }

    async def sample_once(
        self,
        *,
        trigger: str = "periodic",
        now_utc: datetime | None = None,
    ) -> dict[str, Any] | None:
        if not await self.ensure_leadership():
            return None

        client = self._get_diagnostic_redis_client()
        if client is None:
            await self._drop_lock_connection(unlock=True)
            return None

        epoch = self._leader_epoch
        try:
            metrics = await self._collect_redis_server_metrics(client)
            ts_iso = (now_utc or datetime.now(UTC)).astimezone(UTC).isoformat()
            payload: dict[str, Any] = {
                "schema_version": 1,
                "leader_epoch": epoch,
                "written_at": ts_iso,
                "updated_at": ts_iso,
                "leader_worker_id": self.worker_id,
                "status": "ok",
                **metrics,
            }
        except Exception as exc:
            status = "timeout" if _is_timeout_error(exc) else "error"
            if self._redis_client_getter is None:
                await self._close_diag_redis()
            ts_iso = (now_utc or datetime.now(UTC)).astimezone(UTC).isoformat()
            payload = {
                "schema_version": 1,
                "leader_epoch": epoch,
                "written_at": ts_iso,
                "updated_at": ts_iso,
                "leader_worker_id": self.worker_id,
                "status": status,
                "error_type": type(exc).__name__,
            }

        if not self._is_eligible_for_leadership():
            await self._drop_lock_connection(unlock=True)
            return None
        if not await self.verify_leader_alive() or self._leader_epoch != epoch:
            return None

        out_path = self._resolve_ops_dir() / "redis_diag_server.json"
        wrote = await asyncio.to_thread(
            _fenced_write_server_snapshot,
            out_path,
            payload,
            expected_epoch=epoch,
        )
        if not wrote:
            await self._drop_lock_connection(unlock=False)
            return None
        return payload

    async def close(self) -> None:
        await self._drop_lock_connection(unlock=True)


class RedisDiagnosticsService:
    """Lifespan-managed per-worker flush loop + PG-elected single-leader server sampler."""

    _instance: Optional["RedisDiagnosticsService"] = None

    def __init__(
        self,
        *,
        recorder: WorkerDiagnosticsRecorder | None = None,
        sampler: RedisDiagnosticsLeaderSampler | None = None,
        ops_dir: Path | None = None,
        flush_interval_s: float = WORKER_FLUSH_INTERVAL_S,
        server_sample_interval_s: float = SERVER_SAMPLE_INTERVAL_S,
        edge_sample_cooldown_s: float = EDGE_SERVER_SAMPLE_COOLDOWN_S,
    ) -> None:
        self._recorder = recorder or get_worker_diagnostics_recorder()
        self._ops_dir = ops_dir
        self._sampler = sampler or RedisDiagnosticsLeaderSampler(
            worker_id=self._recorder.worker_id,
            ops_dir=ops_dir,
        )
        self._flush_interval_s = float(flush_interval_s)
        self._server_sample_interval_s = float(server_sample_interval_s)
        self._edge_sample_cooldown_s = float(edge_sample_cooldown_s)
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self._edge_event = asyncio.Event()
        self._last_edge_flush_at: float = 0.0
        self._last_edge_server_sample_at: float = 0.0

    @classmethod
    def get_instance(cls) -> "RedisDiagnosticsService":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def notify_edge(self, _reason: str = "") -> None:
        if self._task is None or self._task.done():
            return
        self._edge_event.set()

    def start(self) -> None:
        if not is_redis_diagnostics_enabled():
            logger.info("[redis-diag] disabled via DALTON_REDIS_DIAG_ENABLED")
            return
        if self._task is not None and not self._task.done():
            return
        self._stopping.clear()
        self._edge_event.clear()
        self._recorder.set_edge_callback(self.notify_edge)
        self._task = asyncio.create_task(self._run(), name="dalton-redis-diagnostics")
        logger.info("[redis-diag] worker diagnostics & PG leader sampler started")

    async def stop(self) -> None:
        self._stopping.set()
        self._edge_event.set()
        self._recorder.set_edge_callback(None)
        task, self._task = self._task, None
        if task is not None:
            await cancel_and_join(task)
        try:
            await self._sampler.close()
        except Exception:
            pass

    async def _run(self) -> None:
        next_periodic = 0.0
        while not self._stopping.is_set():
            if not is_redis_diagnostics_enabled():
                if self._sampler.is_leader or getattr(self._sampler, "_lock_conn", None) is not None:
                    try:
                        await self._sampler.close()
                    except Exception:
                        pass
                self._edge_event.clear()
                try:
                    await asyncio.wait_for(
                        self._stopping.wait(),
                        timeout=max(0.2, min(self._flush_interval_s, 5.0)),
                    )
                except asyncio.TimeoutError:
                    pass
                continue

            now = time.monotonic()
            triggered_by_edge = False
            if now >= next_periodic:
                try:
                    await self._recorder.flush_to_file_async(self._ops_dir)
                except Exception:
                    logger.debug("[redis-diag] worker flush failed", exc_info=True)
                try:
                    await self._sampler.sample_once(trigger="periodic")
                except Exception:
                    logger.debug("[redis-diag] server sample failed", exc_info=True)
                next_periodic = time.monotonic() + min(
                    self._flush_interval_s, self._server_sample_interval_s
                )
            elif self._edge_event.is_set():
                self._edge_event.clear()
                triggered_by_edge = True
                if (now - self._last_edge_flush_at) >= EDGE_FLUSH_MIN_INTERVAL_S:
                    self._last_edge_flush_at = now
                    try:
                        await self._recorder.flush_to_file_async(self._ops_dir)
                    except Exception:
                        logger.debug("[redis-diag] edge worker flush failed", exc_info=True)
                if (now - self._last_edge_server_sample_at) >= self._edge_sample_cooldown_s:
                    self._last_edge_server_sample_at = now
                    try:
                        await self._sampler.sample_once(trigger="edge")
                    except Exception:
                        logger.debug("[redis-diag] edge server sample failed", exc_info=True)

            if self._stopping.is_set():
                break
            wait_s = max(0.2, next_periodic - time.monotonic())
            if triggered_by_edge:
                wait_s = min(wait_s, EDGE_FLUSH_MIN_INTERVAL_S)
            try:
                await asyncio.wait_for(self._edge_event.wait(), timeout=wait_s)
            except asyncio.TimeoutError:
                pass


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def evaluate_cluster_alerts(summary: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Evaluate cluster-wide P1 / P2 / P3 alerts from an aggregated summary."""
    alerts: list[dict[str, Any]] = []
    cluster = summary.get("cluster") or {}
    server = summary.get("server") or {}

    transport_lost_5m = int(cluster.get("total_transport_lost_5m", 0) or 0)
    if transport_lost_5m >= 1:
        alerts.append(
            {
                "severity": "P1",
                "code": "redis_diag_p1",
                "reason": "transport_lost",
                "detail": (
                    f"集群 5 分钟内发生 transport_lost={transport_lost_5m} 次"
                    f"（活跃 worker={cluster.get('active_worker_count', 0)}，"
                    f"max_wire_ms={cluster.get('max_wire_ms', 0)}，"
                    f"max_acquire_ms={cluster.get('max_acquire_ms', 0)}，"
                    f"max_loop_lag_5s_ms={cluster.get('max_loop_lag_5s_ms', 0)}）"
                ),
            }
        )

    p2_reasons: list[str] = []
    recovered_5m = int(cluster.get("total_recovered_writes_5m", 0) or 0)
    if recovered_5m >= P2_RECOVERED_5M_THRESHOLD:
        p2_reasons.append(f"recovered_5m={recovered_5m}")
    max_pool_util = float(cluster.get("max_pool_utilization", 0.0) or 0.0)
    if max_pool_util >= P2_POOL_UTILIZATION_THRESHOLD:
        p2_reasons.append(f"pool_util={int(round(max_pool_util * 100))}%")
    max_lag_ms = max(
        float(cluster.get("max_loop_lag_5s_ms", 0.0) or 0.0),
        float(cluster.get("max_loop_lag_60s_ms", 0.0) or 0.0),
        float(cluster.get("max_heartbeat_age_ms", 0.0) or 0.0),
    )
    if max_lag_ms >= P2_LOOP_LAG_MS_THRESHOLD:
        p2_reasons.append(f"loop_lag_ms={round(max_lag_ms, 1)}")
    latest_fork_usec = int(((server.get("stats") or {}).get("latest_fork_usec", 0)) or 0)
    if latest_fork_usec >= P2_LATEST_FORK_USEC_THRESHOLD:
        p2_reasons.append(f"latest_fork_usec={latest_fork_usec}")
    slow_over_100ms = [
        e
        for e in (server.get("slowlog") or [])
        if isinstance(e, Mapping) and int(e.get("duration_us", 0) or 0) >= P2_SLOWLOG_US_THRESHOLD
    ]
    if slow_over_100ms:
        max_slow_ms = max(
            round(int(e.get("duration_us", 0) or 0) / 1000.0, 1) for e in slow_over_100ms
        )
        p2_reasons.append(f"slowlog_ge_100ms={len(slow_over_100ms)}(max={max_slow_ms}ms)")
    if p2_reasons:
        alerts.append(
            {
                "severity": "P2",
                "code": "redis_diag_p2",
                "reason": ",".join(p2_reasons),
                "detail": "Redis 写入链路退化：" + "，".join(p2_reasons),
            }
        )

    max_payload_bytes = int(cluster.get("max_payload_bytes_5m", 0) or 0)
    if max_payload_bytes >= LARGE_PAYLOAD_ALERT_BYTES:
        alerts.append(
            {
                "severity": "P3",
                "code": "redis_diag_p3",
                "reason": "large_payload",
                "detail": f"检测到超大单帧载荷 payload_bytes={max_payload_bytes}（阈值 {LARGE_PAYLOAD_ALERT_BYTES}）",
            }
        )

    return alerts


def aggregate_redis_diagnostics(
    ops_dir: Path | None = None,
    *,
    now: datetime | None = None,
    stale_worker_seconds: float = STALE_WORKER_SECONDS,
    stale_server_seconds: float = STALE_SERVER_SECONDS,
    prune_stale_workers: bool = False,
    include_live_worker: bool = False,
) -> dict[str, Any]:
    """Merge ``redis_diag_server.json`` and active ``redis_diag_worker_*.json`` files."""
    target_dir = ops_dir if ops_dir is not None else get_redis_diag_ops_dir()
    now_dt = (now or datetime.now(UTC)).astimezone(UTC)

    server_data: dict[str, Any] | None = None
    server_path = target_dir / "redis_diag_server.json"
    if server_path.is_file():
        try:
            loaded = json.loads(server_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                written_dt = _parse_iso_utc(loaded.get("written_at") or loaded.get("updated_at"))
                if written_dt is not None and (now_dt - written_dt).total_seconds() <= stale_server_seconds:
                    server_data = loaded
        except Exception:
            server_data = None

    workers_by_id: dict[str, dict[str, Any]] = {}
    pruned_files: list[str] = []
    if target_dir.is_dir():
        for wf in sorted(target_dir.glob("redis_diag_worker_*.json")):
            try:
                loaded = json.loads(wf.read_text(encoding="utf-8"))
                if not isinstance(loaded, dict):
                    raise ValueError("not a dict")
                updated_dt = _parse_iso_utc(loaded.get("updated_at"))
                if updated_dt is None:
                    raise ValueError("missing updated_at")
                if (now_dt - updated_dt).total_seconds() > stale_worker_seconds:
                    if prune_stale_workers:
                        try:
                            wf.unlink()
                            pruned_files.append(wf.name)
                        except OSError:
                            pass
                    continue
                workers_by_id[str(loaded.get("worker_id") or wf.stem)] = loaded
            except Exception:
                if prune_stale_workers:
                    try:
                        if (now_dt.timestamp() - wf.stat().st_mtime) > stale_worker_seconds:
                            wf.unlink()
                            pruned_files.append(wf.name)
                    except OSError:
                        pass

    if include_live_worker:
        live = get_worker_diagnostics_recorder().build_snapshot(now_utc=now_dt)
        workers_by_id[str(live["worker_id"])] = live

    workers = sorted(workers_by_id.values(), key=lambda item: str(item.get("worker_id") or ""))

    total_slow = total_timeout = total_recovered = 0
    total_tl_5m = total_tl_ever = total_large = total_subagent = 0
    max_total_ms = max_queue_ms = max_hc_ms = max_acq_ms = max_wire_ms = 0.0
    max_payload = 0
    max_pool_util = 0.0
    max_pool_util_name: str | None = None
    max_lag_5s = max_lag_60s = max_hb_age = 0.0
    latest_tl_at = ""

    for w in workers:
        counts = w.get("counts") or {}
        lat = w.get("latency_5m") or {}
        lag = w.get("loop_lag") or {}
        pools = w.get("pools") or {}

        total_slow += int(counts.get("slow_writes_5m", 0) or 0)
        total_timeout += int(counts.get("timeout_errors_5m", 0) or 0)
        total_recovered += int(counts.get("recovered_writes_5m", 0) or 0)
        total_tl_5m += int(counts.get("transport_lost_5m", 0) or 0)
        total_tl_ever += int(counts.get("transport_lost_total", 0) or 0)
        total_large += int(counts.get("large_payloads_5m", 0) or 0)
        total_subagent += int(counts.get("active_subagent_streams", 0) or 0)

        tl_at = str(w.get("last_transport_lost_at") or "")
        if tl_at and tl_at > latest_tl_at:
            latest_tl_at = tl_at

        max_total_ms = max(max_total_ms, float(lat.get("max_total_ms", 0.0) or 0.0))
        max_queue_ms = max(max_queue_ms, float(lat.get("max_pool_queue_ms", 0.0) or 0.0))
        max_hc_ms = max(max_hc_ms, float(lat.get("max_health_check_ms", 0.0) or 0.0))
        max_acq_ms = max(max_acq_ms, float(lat.get("max_acquire_ms", 0.0) or 0.0))
        max_wire_ms = max(max_wire_ms, float(lat.get("max_wire_ms", 0.0) or 0.0))
        max_payload = max(max_payload, int(lat.get("max_payload_bytes", 0) or 0))

        max_lag_5s = max(max_lag_5s, float(lag.get("max_5s_ms", 0.0) or 0.0))
        max_lag_60s = max(max_lag_60s, float(lag.get("max_60s_ms", 0.0) or 0.0))
        max_hb_age = max(max_hb_age, float(lag.get("last_heartbeat_age_ms", 0.0) or 0.0))

        for pool_name, pool_stats in pools.items():
            if not isinstance(pool_stats, Mapping):
                continue
            util = float(pool_stats.get("utilization", 0.0) or 0.0)
            if util > max_pool_util:
                max_pool_util = util
                max_pool_util_name = f"{w.get('worker_id')}:{pool_name}"

    summary: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": now_dt.isoformat(),
        "enabled": is_redis_diagnostics_enabled(),
        "stale_worker_seconds": int(stale_worker_seconds),
        "stale_server_seconds": int(stale_server_seconds),
        "pruned_worker_files": pruned_files,
        "cluster": {
            "active_worker_count": len(workers),
            "total_slow_writes_5m": total_slow,
            "total_timeout_errors_5m": total_timeout,
            "total_recovered_writes_5m": total_recovered,
            "total_transport_lost_5m": total_tl_5m,
            "total_transport_lost_ever": total_tl_ever,
            "last_transport_lost_at": latest_tl_at or None,
            "total_large_payloads_5m": total_large,
            "total_active_subagent_streams": total_subagent,
            "max_total_ms": round(max_total_ms, 2),
            "max_pool_queue_ms": round(max_queue_ms, 2),
            "max_health_check_ms": round(max_hc_ms, 2),
            "max_acquire_ms": round(max_acq_ms, 2),
            "max_wire_ms": round(max_wire_ms, 2),
            "max_payload_bytes_5m": max_payload,
            "max_pool_utilization": round(max_pool_util, 4),
            "max_pool_utilization_target": max_pool_util_name,
            "max_loop_lag_5s_ms": round(max_lag_5s, 2),
            "max_loop_lag_60s_ms": round(max_lag_60s, 2),
            "max_heartbeat_age_ms": round(max_hb_age, 2),
        },
        "server": server_data,
        "workers": workers,
    }
    summary["alerts"] = evaluate_cluster_alerts(summary)
    return summary
