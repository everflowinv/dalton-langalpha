"""Exclusive advisory owner lock (``.dalton-host-runner.owner.lock``) for host data-task runners.

Both the standalone ``scripts/dalton/ops/prod/host_task_daemon.py`` (``:8952``) and
(after Batch 5 cutover wiring) ``scripts/dalton/researchdata_bridge.py`` share this
exact exclusive file lock at ``<data_root>/.dalton-host-runner.owner.lock``.
接线轮：桥在宿主任务恢复与接单前也获取同一把锁。

Design invariants (§6.6, §7.1 item 5):
- Pure Python standard library only (safe under system Python without backend deps).
- Acquired BEFORE constructing the host runner state manager, reading
  ``.dalton-host-runner-state.json``, running ``recover_host_runner_state_sync()``,
  or accepting any host-task HTTP requests.
- Uses ``fcntl.flock(fd, LOCK_EX | LOCK_NB)`` (per open-file-description advisory
  lock), enforcing mutual exclusion both across OS processes and across independent
  handles inside the same process.
- Never opens with ``O_TRUNC`` before holding the lock and never unlinks the lock
  file on release, preventing inode-swap races and preserving holder PID diagnostics
  for contending callers.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import socket
import time
from typing import Any

HOST_RUNNER_OWNER_LOCK_FILENAME: str = ".dalton-host-runner.owner.lock"
DEFAULT_HOST_RUNNER_LOCK_TIMEOUT_S: float = 0.0
DEFAULT_HOST_RUNNER_LOCK_POLL_S: float = 0.05


@dataclass(frozen=True)
class HostRunnerOwnerLockMetadata:
    """Diagnostic metadata persisted inside ``<data_root>/.dalton-host-runner.owner.lock``."""

    pid: int | None = None
    service: str = "unknown"
    hostname: str = "unknown"
    started_at: str = "unknown"
    data_root: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "service": self.service,
            "hostname": self.hostname,
            "started_at": self.started_at,
            "data_root": self.data_root,
        }


def resolve_host_runner_lock_file(data_root: Path | str) -> Path:
    """Return canonical ``<data_root>/.dalton-host-runner.owner.lock`` path."""
    return Path(data_root).expanduser().resolve() / HOST_RUNNER_OWNER_LOCK_FILENAME


def read_host_runner_lock_metadata(lock_path: Path) -> HostRunnerOwnerLockMetadata:
    """Best-effort, non-blocking read of holder metadata from ``lock_path``."""
    try:
        raw = lock_path.read_text(encoding="utf-8").strip()
    except OSError:
        return HostRunnerOwnerLockMetadata()
    if not raw:
        return HostRunnerOwnerLockMetadata()
    try:
        parsed = json.loads(raw)
    except Exception:
        return HostRunnerOwnerLockMetadata()
    if not isinstance(parsed, dict):
        return HostRunnerOwnerLockMetadata()
    raw_pid = parsed.get("pid")
    pid = int(raw_pid) if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None
    return HostRunnerOwnerLockMetadata(
        pid=pid,
        service=str(parsed.get("service") or "unknown").strip() or "unknown",
        hostname=str(parsed.get("hostname") or "unknown").strip() or "unknown",
        started_at=str(parsed.get("started_at") or "unknown").strip() or "unknown",
        data_root=str(parsed.get("data_root") or "").strip(),
    )


def format_host_runner_lock_busy_diagnostic(
    lock_path: Path,
    holder: HostRunnerOwnerLockMetadata,
    *,
    timeout_s: float,
) -> str:
    """Format the canonical diagnostic message when ``.dalton-host-runner.owner.lock`` is busy."""
    pid_str = str(holder.pid) if holder.pid is not None else "unknown"
    return (
        f"Host runner owner lock busy: path={lock_path} "
        f"holder_pid={pid_str} "
        f"holder_service={holder.service} "
        f"holder_started_at={holder.started_at} "
        f"timeout_s={timeout_s:.2f}"
    )


class HostRunnerLockBusyError(RuntimeError):
    """Raised when ``<data_root>/.dalton-host-runner.owner.lock`` is already held by another process."""

    def __init__(
        self,
        lock_path: Path,
        holder: HostRunnerOwnerLockMetadata,
        *,
        timeout_s: float,
    ) -> None:
        self.lock_path = Path(lock_path)
        self.holder = holder
        self.holder_pid = holder.pid
        self.holder_service = holder.service
        self.holder_started_at = holder.started_at
        self.timeout_s = float(timeout_s)
        super().__init__(
            format_host_runner_lock_busy_diagnostic(
                self.lock_path,
                holder,
                timeout_s=self.timeout_s,
            )
        )


def resolve_host_runner_lock_timeout_s(
    default: float = DEFAULT_HOST_RUNNER_LOCK_TIMEOUT_S,
) -> float:
    """Parse ``DALTON_HOST_RUNNER_LOCK_TIMEOUT_S`` from environment (clamped to >= 0.0)."""
    raw = os.environ.get("DALTON_HOST_RUNNER_LOCK_TIMEOUT_S", "").strip()
    if not raw:
        return max(0.0, float(default))
    try:
        return max(0.0, float(raw))
    except ValueError:
        return max(0.0, float(default))


def inspect_host_runner_lock_holder(data_root: Path | str) -> dict[str, Any]:
    """Non-blocking probe of ``<data_root>/.dalton-host-runner.owner.lock``."""
    lock_file = resolve_host_runner_lock_file(data_root)
    if not lock_file.exists():
        return {"locked": False, "lock_file": str(lock_file), "meta": None}
    meta = read_host_runner_lock_metadata(lock_file).to_dict()
    try:
        fd = os.open(str(lock_file), os.O_RDWR)
    except OSError:
        return {"locked": False, "lock_file": str(lock_file), "meta": meta}
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return {"locked": False, "lock_file": str(lock_file), "meta": meta}
        except BlockingIOError:
            return {"locked": True, "lock_file": str(lock_file), "meta": meta}
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


class HostRunnerOwnerLock:
    """Process-scoped exclusive ``fcntl.flock`` guard for ``<data_root>/.dalton-host-runner.owner.lock``."""

    def __init__(
        self,
        data_root: Path | str,
        *,
        service_name: str = "com.dalton.host-task-daemon",
        poll_interval_s: float = DEFAULT_HOST_RUNNER_LOCK_POLL_S,
    ) -> None:
        self.data_root = Path(data_root).expanduser().resolve()
        self.lock_path = self.data_root / HOST_RUNNER_OWNER_LOCK_FILENAME
        self.service_name = str(service_name or "com.dalton.host-task-daemon").strip()
        self.poll_interval_s = max(0.005, float(poll_interval_s))
        self._fd: int | None = None
        self._metadata: HostRunnerOwnerLockMetadata | None = None

    @property
    def is_held(self) -> bool:
        return self._fd is not None

    @property
    def held(self) -> bool:
        return self._fd is not None

    @property
    def metadata(self) -> HostRunnerOwnerLockMetadata | None:
        return self._metadata

    def acquire(self, *, timeout_s: float | None = None) -> HostRunnerOwnerLockMetadata:
        """Acquire the exclusive lock or raise :class:`HostRunnerLockBusyError` with holder diagnostics."""
        if self._fd is not None and self._metadata is not None:
            return self._metadata

        eff_timeout = (
            resolve_host_runner_lock_timeout_s()
            if timeout_s is None
            else max(0.0, float(timeout_s))
        )
        self.data_root.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + eff_timeout
        acquired = False
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        holder = read_host_runner_lock_metadata(self.lock_path)
                        raise HostRunnerLockBusyError(
                            self.lock_path,
                            holder,
                            timeout_s=eff_timeout,
                        ) from None
                    time.sleep(min(self.poll_interval_s, remaining))

            meta = HostRunnerOwnerLockMetadata(
                pid=os.getpid(),
                service=self.service_name,
                hostname=socket.gethostname(),
                started_at=datetime.now(timezone.utc).isoformat(),
                data_root=str(self.data_root),
            )
            payload_bytes = (
                json.dumps(meta.to_dict(), ensure_ascii=False, indent=2) + "\n"
            ).encode("utf-8")
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, payload_bytes)
            os.fsync(fd)
            self._fd = fd
            self._metadata = meta
            return meta
        except BaseException:
            if acquired:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def release(self) -> None:
        """Release the exclusive lock (idempotent; never unlinks the lock file)."""
        fd = self._fd
        self._fd = None
        self._metadata = None
        if fd is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                if os is not None:
                    os.close(fd)
            except OSError:
                pass

    def __del__(self) -> None:
        try:
            self.release()
        except Exception:
            pass

    def __enter__(self) -> HostRunnerOwnerLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


__all__ = [
    "DEFAULT_HOST_RUNNER_LOCK_POLL_S",
    "DEFAULT_HOST_RUNNER_LOCK_TIMEOUT_S",
    "HOST_RUNNER_OWNER_LOCK_FILENAME",
    "HostRunnerLockBusyError",
    "HostRunnerOwnerLock",
    "HostRunnerOwnerLockMetadata",
    "format_host_runner_lock_busy_diagnostic",
    "inspect_host_runner_lock_holder",
    "read_host_runner_lock_metadata",
    "resolve_host_runner_lock_file",
    "resolve_host_runner_lock_timeout_s",
]
