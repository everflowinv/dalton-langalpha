#!/usr/bin/env python3
"""Prepare one AM or PM market-digest input batch without a second mail fetch.

The reference digest command labels mail inside that single process. This stage
invokes it at most once per business batch, then syncs TMTB once. A timeout,
crash, or any other uncertain digest result is never retried. Recovery reads
only the expected ``digest_YYYY-MM-DD_PERIOD.json`` under the configured output
directory. A confirmed ``output_file`` must name that expected file; any other
path is rejected and is not opened.

The child process group is reaped when the leader exits or the timeout expires.
Descendants that still hold the pipes are included. Each pipe reader owns a
duplicate descriptor and exits before the stream that owns the original is closed.
Optional ``input_bytes`` is written on a side thread while those readers drain,
and that writer is joined on exit and on timeout. The default leaves stdin as
``DEVNULL``.

Credentials stay in the child environment built by
``build_nonarchive_subprocess_env``. This module does not read shell profiles,
``.env`` files, or ``gws`` credential stores.

``status`` prints metadata and hashes. ``read`` returns the saved batch for the
research step and does not accept a filesystem path.

``prepare_execution_inputs`` binds one canonical automation execution id to one
prepared attempt. A later call keeps that attempt, including after midnight,
and does not start another digest command.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import select
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Protocol
import uuid

logger = logging.getLogger(__name__)

HKT = timezone(timedelta(hours=8))

PRIORITY_SENDERS: tuple[str, ...] = (
    "Jeffrey Favuzza",
    "Peter Callahan",
    "Christian DeGrasse",
)
FUNDA_SOURCE = "funda-ai"

DIGEST_FILE_STATUSES = frozenset({"emails_fetched", "reused_existing", "already_fetched"})
DIGEST_EMPTY_STATUS = "no_new_emails"
TMTB_STATUSES = frozenset({"new_docs", "reused_existing", "no_new_docs"})
TMTB_UNAVAILABLE = "alphaengine_unavailable"

DEFAULT_TIMEOUT_SECONDS = 900.0
MAX_TIMEOUT_SECONDS = 3600.0
DEFAULT_STDOUT_LIMIT_BYTES = 1024 * 1024
MAX_STDOUT_LIMIT_BYTES = 2 * 1024 * 1024
DEFAULT_STDERR_LIMIT_BYTES = 0
MAX_STDERR_LIMIT_BYTES = 64 * 1024
MAX_STDIN_BYTES = 2 * 1024 * 1024
MAX_JSON_BYTES = 32 * 1024 * 1024
DEFAULT_READ_MAX_BYTES = 32 * 1024 * 1024
HARD_READ_MAX_BYTES = 64 * 1024 * 1024
MAX_ATTEMPT_BYTES = 1024 * 1024
SCHEMA = 1
_RUNTIME_KEYS = (
    "_state_root",
    "_digest_doc",
    "_digest_raw",
    "_tmtb_snapshot",
    "_tmtb_source",
    "_tmtb_meta",
    "mail_bundle",
    "_mail_proxy",
)
_TERMINAL_DIGEST_OUTCOMES = frozenset(
    {"emails_fetched", "reused_existing", DIGEST_EMPTY_STATUS, "recovered"}
)
_STATUS_TEXT_LIMIT = 80

_CONFIG_KEYS = frozenset(
    {
        "state_root",
        "skill_dir",
        "tmtb_script",
        "python",
        "repo_root",
        "digest_output_dir",
        "tmtb_output_dir",
        "timeout_seconds",
        "stdout_limit_bytes",
        "stderr_limit_bytes",
    }
)
_DATE_RE_LEN = 10
_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()
_FRESH_SKEW_SECONDS = 2.0
_GROUP_SIGNAL_WAIT_SECONDS = 0.5
_PIPE_JOIN_SECONDS = 1.0
_PIPE_POLL_SECONDS = 0.05


class PrepareConfigError(ValueError):
    """Operator configuration is missing, relative, or not allowed."""


def _load_build_nonarchive_subprocess_env() -> Callable[..., dict[str, str]]:
    try:
        from scripts.dalton.bridge_subprocess_env import (
            build_nonarchive_subprocess_env as builder,
        )
    except ImportError:
        import importlib.util

        path = Path(__file__).resolve().with_name("bridge_subprocess_env.py")
        spec = importlib.util.spec_from_file_location("dalton_bridge_subprocess_env", path)
        if spec is None or spec.loader is None:
            raise
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        builder = module.build_nonarchive_subprocess_env
    return builder


build_nonarchive_subprocess_env = _load_build_nonarchive_subprocess_env()


class JsonCommandRunner(Protocol):
    def __call__(
        self,
        argv: list[str],
        *,
        env: Mapping[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Callable[[int], None] | None = None,
        input_bytes: bytes | None = None,
    ) -> ChildResult: ...


class NonarchiveEnvBuilder(Protocol):
    def __call__(
        self,
        base_env: Mapping[str, str] | None = None,
        *,
        extra_env: Mapping[str, str] | None = None,
        drop_keys: Iterable[str] = (),
        allow_keys: Iterable[str] = (),
        repo_root: Path | None = None,
    ) -> dict[str, str]: ...


@dataclass(frozen=True)
class ChildResult:
    """Bounded result of one child command. Stderr text is not retained."""

    returncode: int | None
    stdout: str
    stdout_truncated: bool
    stderr_byte_count: int
    stderr_truncated: bool
    timed_out: bool
    pid: int | None
    still_running: bool


@dataclass(frozen=True)
class PrepareConfig:
    """Absolute paths the operator supplied. No secret values."""

    state_root: Path
    skill_dir: Path
    tmtb_script: Path
    python_executable: Path
    repo_root: Path
    digest_output_dir: Path | None = None
    tmtb_output_dir: Path | None = None
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    stdout_limit_bytes: int = DEFAULT_STDOUT_LIMIT_BYTES
    stderr_limit_bytes: int = DEFAULT_STDERR_LIMIT_BYTES


def default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def hong_kong_date(now: datetime | None = None) -> str:
    current = now if now is not None else datetime.now(HKT)
    if current.tzinfo is None:
        raise PrepareConfigError("now must be timezone-aware")
    return current.astimezone(HKT).strftime("%Y-%m-%d")


def _normalize_period(period: str) -> str:
    value = str(period or "").strip().upper()
    if value not in {"AM", "PM"}:
        raise PrepareConfigError("period must be AM or PM")
    return value


def _valid_date(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != _DATE_RE_LEN:
        return None
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None
    if parsed.strftime("%Y-%m-%d") != value:
        return None
    return value


def _next_date(value: str) -> str:
    parsed = datetime.strptime(value, "%Y-%m-%d")
    return (parsed + timedelta(days=1)).strftime("%Y-%m-%d")


def _previous_date(value: str) -> str:
    parsed = datetime.strptime(value, "%Y-%m-%d")
    return (parsed - timedelta(days=1)).strftime("%Y-%m-%d")


def _may_cross_midnight(now: datetime, timeout_seconds: float) -> bool:
    current = now.astimezone(HKT)
    midnight = (current + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return current + timedelta(seconds=timeout_seconds) >= midnight


def _mkdir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    _mkdir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    closed = False
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(payload)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
        os.close(fd)
        closed = True
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
        except OSError:
            dir_fd = -1
        if dir_fd >= 0:
            try:
                os.fsync(dir_fd)
            except OSError:
                pass
            finally:
                os.close(dir_fd)
    except BaseException:
        if not closed:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    _atomic_write_bytes(path, encoded + b"\n")


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _combined_hash(parts: list[tuple[str, bytes]]) -> str:
    digest = hashlib.sha256()
    for name, data in parts:
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(data)).encode("ascii"))
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest()


def _read_regular_bytes(path: Path, max_bytes: int) -> bytes:
    if path.is_symlink():
        raise _OutputRejected("symlink")
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise _OutputRejected("symlink" if getattr(exc, "errno", None) in {62, 40} else "unreadable") from exc
    try:
        st = os.fstat(fd)
        if not _is_reg(st.st_mode):
            raise _OutputRejected("not_regular")
        if st.st_size > max_bytes:
            raise _OutputRejected("too_large")
        chunks: list[bytes] = []
        remaining = st.st_size
        while remaining:
            block = os.read(fd, min(1024 * 1024, remaining))
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _is_reg(mode: int) -> bool:
    return (mode & 0o170000) == 0o100000


class _OutputRejected(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def _parse_json_object(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    if isinstance(value, dict):
        return value
    return None


def _thread_lock_for(path: Path) -> threading.Lock:
    key = str(path)
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def _period_lock(state_root: Path, period: str):
    """Period-wide lock so a prepare that crosses midnight cannot race another."""

    lock_dir = state_root / "locks"
    _mkdir(lock_dir)
    lock_path = lock_dir / f"prepare_{period}.lock"
    thread_lock = _thread_lock_for(lock_path.resolve())
    with thread_lock:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@contextmanager
def _shadow_lock(state_root: Path, period: str):
    """Dedicated lock for isolated shadow-compare runs.

    Completely separate from ``_period_lock`` and ``_execution_lock`` so shadow
    scanning and reconciliation NEVER block formal prepare or read requests.
    """
    lock_dir = state_root / "locks"
    if lock_dir.is_symlink():
        raise PrepareConfigError("state record must be a regular file")
    _mkdir(lock_dir)
    lock_path = lock_dir / f"shadow_{period}.lock"
    if lock_path.is_symlink() or not _contained(lock_path, lock_dir):
        raise PrepareConfigError("state record must be a regular file")
    thread_lock = _thread_lock_for(lock_path.resolve())
    with thread_lock:
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(lock_path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _shadow_state_path(state_root: Path, period: str, date_str: str) -> Path:
    safe_date = re.sub(r"[^0-9-]+", "_", str(date_str or "").strip())[:16] or "unknown"
    return state_root / "shadow_state" / period / f"{safe_date}.json"


def _save_shadow_state(
    state_root: Path,
    period: str,
    date_str: str,
    shadow_state: Mapping[str, Any],
) -> None:
    _atomic_json(_shadow_state_path(state_root, period, date_str), dict(shadow_state))


def _load_shadow_state(
    state_root: Path,
    period: str,
    date_str: str,
) -> dict[str, Any] | None:
    return _load_state_json(_shadow_state_path(state_root, period, date_str), MAX_JSON_BYTES)


def _signal_owned_group(pid: int, sig: int, *, leader_alive: bool) -> bool:
    """Signal the session started for ``pid``. Never signal this process group."""

    if pid <= 1 or pid == os.getpid():
        return False
    own_group = os.getpgrp()
    if leader_alive:
        try:
            pgid = os.getpgid(pid)
        except ProcessLookupError:
            pgid = pid
        except OSError:
            return False
        # start_new_session makes the leader pid the process group id.
        if pgid != pid:
            return False
    else:
        try:
            os.getpgid(pid)
        except ProcessLookupError:
            pgid = pid
        except OSError:
            return False
        else:
            # The leader pid is alive again, so it is not our exited child.
            return False
    if pgid <= 1 or pgid == own_group or pgid == os.getpid():
        return False
    try:
        os.killpg(pgid, sig)
    except OSError:
        return False
    return True


def _reap_group(proc: subprocess.Popen[bytes]) -> None:
    """End the owned process group even after the leader has exited."""

    pid = proc.pid
    if not isinstance(pid, int) or pid <= 1:
        return
    if _signal_owned_group(pid, signal.SIGTERM, leader_alive=proc.poll() is None) and proc.poll() is None:
        try:
            proc.wait(timeout=_GROUP_SIGNAL_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            pass
    if _signal_owned_group(pid, signal.SIGKILL, leader_alive=proc.poll() is None) and proc.poll() is None:
        try:
            proc.wait(timeout=_GROUP_SIGNAL_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            pass


def _take_ready(
    fd: int,
    limit: int,
    chunks: list[bytes],
    kept: int,
    total: int,
    truncated: bool,
) -> tuple[int, int, bool, bool]:
    """Read bytes already queued on a nonblocking fd. The last flag is EOF."""

    while True:
        try:
            block = os.read(fd, 65536)
        except BlockingIOError:
            return kept, total, truncated, False
        except OSError:
            return kept, total, truncated, True
        if not block:
            return kept, total, truncated, True
        total += len(block)
        if kept < limit:
            room = limit - kept
            chunks.append(block[:room])
            kept += min(len(block), room)
            if len(block) > room:
                truncated = True
        else:
            truncated = True


def _read_fd(
    fd: int,
    limit: int,
    box: dict[str, tuple[bytes, int, bool]],
    stop: threading.Event,
) -> None:
    """Drain one owned nonblocking fd until EOF or ``stop``.

    The fd is closed on the way out, before this thread can observe a reused
    descriptor. It is not a descriptor owned by a ``BufferedReader``.
    """

    chunks: list[bytes] = []
    kept = 0
    total = 0
    truncated = False
    poller = select.poll()
    timeout_ms = max(1, int(_PIPE_POLL_SECONDS * 1000))
    try:
        poller.register(fd, select.POLLIN)
        while True:
            if stop.is_set():
                kept, total, truncated, _eof = _take_ready(fd, limit, chunks, kept, total, truncated)
                break
            try:
                ready = poller.poll(timeout_ms)
            except OSError:
                break
            if not ready:
                continue
            kept, total, truncated, eof = _take_ready(fd, limit, chunks, kept, total, truncated)
            if eof:
                break
    finally:
        box["value"] = (b"".join(chunks), total, truncated)
        try:
            os.close(fd)
        except OSError:
            pass


def _start_pipe_reader(
    stream: Any,
    limit: int,
    box: dict[str, tuple[bytes, int, bool]],
) -> tuple[threading.Thread, threading.Event] | None:
    """Start a reader on a duplicate of ``stream``'s fd. ``stream`` keeps its own."""

    if stream is None:
        return None
    try:
        source = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return None
    owned = os.dup(source)
    try:
        os.set_blocking(owned, False)
        stop = threading.Event()
        thread = threading.Thread(
            target=_read_fd,
            args=(owned, limit, box, stop),
            daemon=True,
        )
        thread.start()
    except BaseException:
        os.close(owned)
        raise
    return thread, stop


def _finish_pipe(
    reader: tuple[threading.Thread, threading.Event] | None,
    stream: Any,
) -> None:
    """Stop the reader, join it, then close the stream that owns the original fd."""

    if reader is None:
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
        return
    thread, stop = reader
    stop.set()
    thread.join(timeout=_PIPE_JOIN_SECONDS)
    if thread.is_alive():
        return
    if stream is not None:
        try:
            stream.close()
        except OSError:
            pass


def _write_stdin(stream: Any, payload: bytes) -> None:
    """Write ``payload`` from a side thread, then close stdin so the child sees EOF."""

    try:
        if stream is None:
            return
        view = memoryview(payload)
        offset = 0
        fd = stream.fileno()
        while offset < len(view):
            written = os.write(fd, view[offset:])
            if written <= 0:
                break
            offset += written
    except Exception:
        return
    finally:
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _finish_writer(thread: threading.Thread | None, stream: Any) -> None:
    """Join the stdin writer. Close a pipe the writer never took."""

    if thread is None:
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
        return
    thread.join(timeout=_PIPE_JOIN_SECONDS)


def run_json_command(
    argv: list[str],
    *,
    env: Mapping[str, str],
    timeout_seconds: float,
    stdout_limit_bytes: int,
    stderr_limit_bytes: int,
    on_spawn: Callable[[int], None] | None = None,
    input_bytes: bytes | None = None,
) -> ChildResult:
    """Run ``argv`` with ``shell=False``, a bounded timeout, and bounded stdout.

    ``on_spawn`` runs after the process exists and before the wait, so the caller
    can persist the pid before a crash. The owned process group is reaped when
    the leader exits or the timeout expires, including descendants that still
    hold the pipes. Pipe readers are joined before their streams are closed.
    ``input_bytes=None`` keeps stdin on ``DEVNULL``. Any other value is bytes
    of at most 2MiB, written on a side thread that starts with the stdout and
    stderr drains and is joined after the process group is reaped. This function
    does not start another process.
    """

    if (
        not isinstance(argv, list)
        or not argv
        or any(not isinstance(item, str) or not item or "\x00" in item for item in argv)
    ):
        raise PrepareConfigError("argv must be a non-empty list of strings")
    if timeout_seconds <= 0:
        raise PrepareConfigError("timeout_seconds must be positive")
    if input_bytes is not None:
        if not isinstance(input_bytes, bytes) or len(input_bytes) > MAX_STDIN_BYTES:
            raise PrepareConfigError("input_bytes must be at most 2MiB of bytes")
    child_env = {str(key): str(value) for key, value in env.items() if value is not None}
    cwd: str | None = None
    if len(argv) >= 2 and argv[1].startswith(os.sep):
        parent = Path(argv[1]).resolve().parent
        if parent.is_dir():
            cwd = str(parent)
    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "stdin": subprocess.DEVNULL if input_bytes is None else subprocess.PIPE,
        "env": child_env,
        "cwd": cwd,
        "shell": False,
        "start_new_session": True,
    }
    if input_bytes is not None:
        popen_kwargs["bufsize"] = 0
    proc = subprocess.Popen(argv, **popen_kwargs)
    out_box: dict[str, tuple[bytes, int, bool]] = {}
    err_box: dict[str, tuple[bytes, int, bool]] = {}
    out_reader: tuple[threading.Thread, threading.Event] | None = None
    err_reader: tuple[threading.Thread, threading.Event] | None = None
    writer: threading.Thread | None = None
    timed_out = False
    try:
        if on_spawn is not None:
            on_spawn(proc.pid)
        out_reader = _start_pipe_reader(proc.stdout, stdout_limit_bytes, out_box)
        err_reader = _start_pipe_reader(proc.stderr, stderr_limit_bytes, err_box)
        if input_bytes is not None:
            writer = threading.Thread(
                target=_write_stdin,
                args=(proc.stdin, input_bytes),
                name="market-digest-stdin",
                daemon=True,
            )
            writer.start()
        try:
            proc.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
    finally:
        _reap_group(proc)
        _finish_writer(writer, None if input_bytes is None else proc.stdin)
        _finish_pipe(out_reader, proc.stdout)
        _finish_pipe(err_reader, proc.stderr)
    stdout_raw, _, stdout_truncated = out_box.get("value", (b"", 0, False))
    _, stderr_total, stderr_truncated = err_box.get("value", (b"", 0, False))
    return ChildResult(
        returncode=proc.returncode,
        stdout=stdout_raw.decode("utf-8", errors="replace"),
        stdout_truncated=stdout_truncated,
        stderr_byte_count=stderr_total,
        stderr_truncated=stderr_truncated,
        timed_out=timed_out,
        pid=proc.pid,
        still_running=proc.poll() is None,
    )


def _as_absolute(path: Path | None, label: str) -> Path:
    if path is None:
        raise PrepareConfigError(f"{label} is required")
    if not isinstance(path, Path):
        path = Path(path)
    if not path.is_absolute():
        raise PrepareConfigError(f"{label} must be an absolute path")
    return path


def _as_dir(path: Path, label: str, *, must_exist: bool) -> Path:
    if path.is_symlink():
        resolved = path.resolve()
    else:
        resolved = path
    if must_exist:
        if not resolved.is_dir():
            raise PrepareConfigError(f"{label} must be an existing directory")
        return resolved.resolve()
    if resolved.exists() and not resolved.is_dir():
        raise PrepareConfigError(f"{label} must be a directory")
    return resolved.resolve() if resolved.exists() else resolved


def _as_file(path: Path, label: str) -> Path:
    resolved = path.resolve()
    if not resolved.is_file():
        raise PrepareConfigError(f"{label} must be an existing file")
    return resolved


def _check_bounds(config: PrepareConfig) -> PrepareConfig:
    timeout = float(config.timeout_seconds)
    if timeout < 1 or timeout > MAX_TIMEOUT_SECONDS:
        raise PrepareConfigError("timeout_seconds is outside 1..3600")
    stdout_limit = int(config.stdout_limit_bytes)
    stderr_limit = int(config.stderr_limit_bytes)
    if isinstance(config.stdout_limit_bytes, bool) or not 1024 <= stdout_limit <= MAX_STDOUT_LIMIT_BYTES:
        raise PrepareConfigError("stdout_limit_bytes is outside 1024..2097152")
    if isinstance(config.stderr_limit_bytes, bool) or not 0 <= stderr_limit <= MAX_STDERR_LIMIT_BYTES:
        raise PrepareConfigError("stderr_limit_bytes is outside 0..65536")
    return PrepareConfig(
        state_root=config.state_root,
        skill_dir=config.skill_dir,
        tmtb_script=config.tmtb_script,
        python_executable=config.python_executable,
        repo_root=config.repo_root,
        digest_output_dir=config.digest_output_dir,
        tmtb_output_dir=config.tmtb_output_dir,
        timeout_seconds=timeout,
        stdout_limit_bytes=stdout_limit,
        stderr_limit_bytes=stderr_limit,
    )


def validate_config(config: PrepareConfig) -> PrepareConfig:
    state_root = _as_dir(_as_absolute(config.state_root, "state_root"), "state_root", must_exist=False)
    skill_dir = _as_dir(_as_absolute(config.skill_dir, "skill_dir"), "skill_dir", must_exist=True)
    tmtb_script = _as_file(_as_absolute(config.tmtb_script, "tmtb_script"), "tmtb_script")
    python_executable = _as_absolute(config.python_executable, "python")
    _as_file(python_executable, "python")
    if not os.access(python_executable, os.X_OK):
        raise PrepareConfigError("python must be executable")
    repo_root = _as_dir(
        _as_absolute(config.repo_root, "repo_root"),
        "repo_root",
        must_exist=True,
    )
    if config.digest_output_dir is None:
        digest_output = skill_dir / "output"
    else:
        digest_output = _as_dir(
            _as_absolute(config.digest_output_dir, "digest_output_dir"),
            "digest_output_dir",
            must_exist=False,
        )
    if config.tmtb_output_dir is None:
        tmtb_output = tmtb_script.parent.parent / "state" / "tmtb-alphaengine"
    else:
        tmtb_output = _as_dir(
            _as_absolute(config.tmtb_output_dir, "tmtb_output_dir"),
            "tmtb_output_dir",
            must_exist=False,
        )
    digest_script = (skill_dir / "scripts" / "market_digest_cli.py").resolve()
    try:
        digest_script.relative_to(skill_dir.resolve())
    except ValueError as exc:
        raise PrepareConfigError("market_digest_cli.py must stay inside skill_dir") from exc
    if not digest_script.is_file():
        raise PrepareConfigError("skill_dir must contain scripts/market_digest_cli.py")
    checked = _check_bounds(
        PrepareConfig(
            state_root=state_root,
            skill_dir=skill_dir,
            tmtb_script=tmtb_script,
            python_executable=python_executable,
            repo_root=repo_root,
            digest_output_dir=digest_output,
            tmtb_output_dir=tmtb_output,
            timeout_seconds=config.timeout_seconds,
            stdout_limit_bytes=config.stdout_limit_bytes,
            stderr_limit_bytes=config.stderr_limit_bytes,
        )
    )
    if checked.digest_output_dir == checked.state_root or checked.tmtb_output_dir == checked.state_root:
        raise PrepareConfigError("state_root must be distinct from output directories")
    return checked


def _reject_config_mapping(raw: Mapping[str, Any]) -> None:
    unknown = [str(key) for key in raw if str(key) not in _CONFIG_KEYS]
    if unknown:
        raise PrepareConfigError("config contains a key that is not allowed: " + ", ".join(sorted(unknown)))


def _config_path_value(raw: Mapping[str, Any], key: str) -> Path | None:
    if key not in raw or raw[key] is None:
        return None
    value = raw[key]
    if not isinstance(value, str) or not value or "\x00" in value or "\n" in value:
        raise PrepareConfigError(f"config {key} must be a path string")
    return Path(value)


def load_prepare_config(
    *,
    config_path: Path | None = None,
    state_root: Path | None = None,
    skill_dir: Path | None = None,
    tmtb_script: Path | None = None,
    python_executable: Path | None = None,
    repo_root: Path | None = None,
    digest_output_dir: Path | None = None,
    tmtb_output_dir: Path | None = None,
    timeout_seconds: float | None = None,
    stdout_limit_bytes: int | None = None,
    stderr_limit_bytes: int | None = None,
) -> PrepareConfig:
    """Merge an explicit JSON config with flags. Flags win. Secrets are rejected."""

    file_values: dict[str, Any] = {}
    if config_path is not None:
        path = _as_file(_as_absolute(config_path, "config"), "config")
        if path.stat().st_size > 64 * 1024:
            raise PrepareConfigError("config file is too large")
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise PrepareConfigError("config file is not JSON") from exc
        if not isinstance(loaded, dict):
            raise PrepareConfigError("config file must be a JSON object")
        _reject_config_mapping(loaded)
        file_values = loaded
    merged_state = state_root if state_root is not None else _config_path_value(file_values, "state_root")
    merged_skill = skill_dir if skill_dir is not None else _config_path_value(file_values, "skill_dir")
    merged_tmtb = tmtb_script if tmtb_script is not None else _config_path_value(file_values, "tmtb_script")
    merged_python = (
        python_executable if python_executable is not None else _config_path_value(file_values, "python")
    )
    merged_repo = repo_root if repo_root is not None else _config_path_value(file_values, "repo_root")
    if merged_repo is None:
        merged_repo = default_repo_root()
    merged_digest = (
        digest_output_dir
        if digest_output_dir is not None
        else _config_path_value(file_values, "digest_output_dir")
    )
    merged_tmtb_out = (
        tmtb_output_dir
        if tmtb_output_dir is not None
        else _config_path_value(file_values, "tmtb_output_dir")
    )
    merged_timeout = timeout_seconds
    if merged_timeout is None and "timeout_seconds" in file_values:
        raw_timeout = file_values["timeout_seconds"]
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
            raise PrepareConfigError("config timeout_seconds must be a number")
        merged_timeout = float(raw_timeout)
    if merged_timeout is None:
        merged_timeout = DEFAULT_TIMEOUT_SECONDS
    merged_stdout = stdout_limit_bytes
    if merged_stdout is None and "stdout_limit_bytes" in file_values:
        raw_stdout = file_values["stdout_limit_bytes"]
        if isinstance(raw_stdout, bool) or not isinstance(raw_stdout, int):
            raise PrepareConfigError("config stdout_limit_bytes must be an integer")
        merged_stdout = raw_stdout
    if merged_stdout is None:
        merged_stdout = DEFAULT_STDOUT_LIMIT_BYTES
    merged_stderr = stderr_limit_bytes
    if merged_stderr is None and "stderr_limit_bytes" in file_values:
        raw_stderr = file_values["stderr_limit_bytes"]
        if isinstance(raw_stderr, bool) or not isinstance(raw_stderr, int):
            raise PrepareConfigError("config stderr_limit_bytes must be an integer")
        merged_stderr = raw_stderr
    if merged_stderr is None:
        merged_stderr = DEFAULT_STDERR_LIMIT_BYTES
    return validate_config(
        PrepareConfig(
            state_root=merged_state if merged_state is not None else Path(""),
            skill_dir=merged_skill if merged_skill is not None else Path(""),
            tmtb_script=merged_tmtb if merged_tmtb is not None else Path(""),
            python_executable=merged_python if merged_python is not None else Path(""),
            repo_root=merged_repo,
            digest_output_dir=merged_digest,
            tmtb_output_dir=merged_tmtb_out,
            timeout_seconds=merged_timeout,
            stdout_limit_bytes=merged_stdout,
            stderr_limit_bytes=merged_stderr,
        )
    )


def _attempt_path(state_root: Path, period: str, started_date: str) -> Path:
    return state_root / "attempts" / period / f"{started_date}.json"


def _index_path(state_root: Path, period: str, authoritative_date: str) -> Path:
    return state_root / "index" / period / f"{authoritative_date}.json"


def _load_state_json(path: Path, max_bytes: int) -> dict[str, Any] | None:
    if path.is_symlink():
        raise PrepareConfigError("state record must be a regular file")
    if not path.exists():
        return None
    try:
        raw = _read_regular_bytes(path, max_bytes)
    except _OutputRejected:
        return None
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    if isinstance(value, dict):
        return value
    return None


def _save_attempt(state_root: Path, attempt: dict[str, Any]) -> None:
    _atomic_json(_attempt_path(state_root, attempt["period"], attempt["started_hkt_date"]), attempt)


def _pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _iter_attempts(state_root: Path, period: str) -> list[dict[str, Any]]:
    directory = state_root / "attempts" / period
    if not directory.is_dir():
        return []
    found: list[dict[str, Any]] = []
    for path in sorted(directory.iterdir()):
        if path.name.startswith("."):
            continue
        started = _valid_date(path.stem)
        if started is None:
            continue
        loaded = _load_state_json(path, MAX_ATTEMPT_BYTES)
        if loaded is None:
            continue
        if loaded.get("period") != period or loaded.get("started_hkt_date") != started:
            continue
        found.append(loaded)
    return found


def _batch_dir(state_root: Path, period: str, authoritative_date: str) -> Path:
    return state_root / "batches" / period / authoritative_date


def _digest_filename(date_value: str, period: str) -> str:
    return f"digest_{date_value}_{period}.json"


def _tmtb_filename(date_value: str, period: str) -> str:
    return f"tmtb_{date_value}_{period}.json"


def _expected_file(directory: Path, filename: str) -> Path:
    if Path(filename).name != filename or "/" in filename or "\\" in filename:
        raise _OutputRejected("filename")
    return directory / filename


def _load_json_file(path: Path) -> tuple[dict[str, Any] | None, bytes | None, str | None]:
    # A dangling symlink is not a missing file. exists() would follow it and
    # let a no_new_emails stdout hide an unreadable expected path.
    if path.is_symlink():
        return None, None, "symlink"
    if not path.exists():
        return None, None, "missing"
    try:
        raw = _read_regular_bytes(path, MAX_JSON_BYTES)
    except _OutputRejected as exc:
        return None, None, exc.reason
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None, None, "invalid_json"
    if not isinstance(value, dict):
        return None, None, "not_object"
    return value, raw, None


def _emails_ok(doc: Mapping[str, Any], date_value: str, period: str) -> str | None:
    """Same date / period / emails check as the digest CLI (``feishu_mail_ingest`` beside this file)."""
    script_dir = str(Path(__file__).resolve().parent / "research_runtime" / "scripts")
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    import feishu_mail_ingest as fmi  # type: ignore[import-not-found]

    return fmi.formal_snapshot_shape_error(doc, date_str=date_value, period=period)


def _load_digest_file(
    config: PrepareConfig,
    date_value: str,
    period: str,
) -> tuple[dict[str, Any] | None, bytes | None, Path | None, str | None]:
    directory = config.digest_output_dir
    assert directory is not None
    path = _expected_file(directory, _digest_filename(date_value, period))
    doc, raw, error = _load_json_file(path)
    if error:
        return None, None, path, error
    assert doc is not None
    field_error = _emails_ok(doc, date_value, period)
    if field_error:
        return None, None, path, field_error
    return doc, raw, path, None


def _tmtb_file_ok(doc: Mapping[str, Any], date_value: str, period: str) -> str | None:
    if doc.get("date") != date_value:
        return "date_mismatch"
    if doc.get("period") != period:
        return "period_mismatch"
    if "docs" in doc and (
        not isinstance(doc.get("docs"), list) or any(not isinstance(item, dict) for item in doc["docs"])
    ):
        return "docs_invalid"
    if "pending_snippets" in doc and not isinstance(doc.get("pending_snippets"), list):
        return "pending_invalid"
    if "docs" not in doc and "pending_snippets" not in doc:
        return "docs_missing"
    return None


def _load_tmtb_file(
    config: PrepareConfig,
    date_value: str,
    period: str,
) -> tuple[dict[str, Any] | None, bytes | None, Path | None, str | None]:
    directory = config.tmtb_output_dir
    assert directory is not None
    path = _expected_file(directory, _tmtb_filename(date_value, period))
    doc, raw, error = _load_json_file(path)
    if error:
        return None, None, path, error
    assert doc is not None
    field_error = _tmtb_file_ok(doc, date_value, period)
    if field_error:
        return None, None, path, field_error
    return doc, raw, path, None


def _is_fresh(path: Path, started_unix: float) -> bool:
    try:
        modified = path.lstat().st_mtime
    except OSError:
        return False
    return modified + _FRESH_SKEW_SECONDS >= started_unix


def _short_text(value: object, limit: int = _STATUS_TEXT_LIMIT) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    if not cleaned:
        return None
    return cleaned[:limit]


def _int_field(obj: Mapping[str, Any], names: tuple[str, ...]) -> int | None:
    for name in names:
        value = obj.get(name)
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
        if isinstance(value, list) and name.startswith("pending"):
            return len(value)
    return None


def _priority_presence(emails: list[dict[str, Any]]) -> dict[str, bool]:
    presence = {name: False for name in PRIORITY_SENDERS}
    for mail in emails:
        haystack = " ".join(str(mail.get(key) or "") for key in ("from", "sender", "from_name")).lower()
        for name in PRIORITY_SENDERS:
            if name.lower() in haystack:
                presence[name] = True
    return presence


def _funda_metadata(
    emails: list[dict[str, Any]],
    funda_ingestion: object,
) -> dict[str, Any]:
    eligible = 0
    excluded = 0
    for mail in emails:
        if mail.get("source") != FUNDA_SOURCE:
            continue
        if mail.get("research_eligible") is False:
            excluded += 1
        else:
            eligible += 1
    status = None
    pending_documents = None
    received = None
    if isinstance(funda_ingestion, dict):
        status = _short_text(funda_ingestion.get("status"))
        pending_documents = _int_field(funda_ingestion, ("pending_documents", "pending"))
        received = _int_field(funda_ingestion, ("received",))
    index_pending = status in {"partial", "pending"} or (pending_documents or 0) > 0
    return {
        "research_eligible_count": eligible,
        "research_excluded_count": excluded,
        "status": status,
        "received": received,
        "pending_documents": pending_documents,
        "index_pending": index_pending,
    }


def _image_backlog(image_ingestion: object) -> dict[str, Any]:
    status = None
    sources: dict[str, Any] = {}
    if isinstance(image_ingestion, dict):
        status = _short_text(image_ingestion.get("status"))
        raw_sources = image_ingestion.get("sources")
        if isinstance(raw_sources, dict):
            for key in ("funda-ai", "sales-notes"):
                source = raw_sources.get(key)
                if not isinstance(source, dict):
                    continue
                sources[key] = {
                    "pending": _int_field(source, ("pending", "pending_count", "pending_images")),
                    "historical_backlog": _int_field(
                        source,
                        ("backlog", "historical_backlog", "historical"),
                    ),
                    "status": _short_text(source.get("status")),
                }
    return {"status": status, "sources": sources}


def _blank_result(attempt: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "ok": False,
        "usable": False,
        "preparation_status": "unresolved",
        "reason": None,
        "period": attempt["period"],
        "started_hkt_date": attempt["started_hkt_date"],
        "authoritative_date": attempt.get("authoritative_date"),
        "execution_id": attempt["execution_id"],
        "digest_outcome": (attempt.get("digest") or {}).get("outcome"),
        "emails_count": None,
        "priority_senders": None,
        "funda": None,
        "image_backlog": None,
        "tmtb": None,
        "hashes": None,
        "batch_id": None,
    }


def _set_result(attempt: dict[str, Any], **updates: Any) -> None:
    result = _blank_result(attempt)
    stored = attempt.get("result")
    if isinstance(stored, dict):
        for key in result:
            if key in stored:
                result[key] = stored[key]
    result.update(updates)
    result["schema"] = SCHEMA
    result["period"] = attempt["period"]
    result["started_hkt_date"] = attempt["started_hkt_date"]
    result["execution_id"] = attempt["execution_id"]
    attempt["result"] = result


def _public_from_attempt(
    attempt: Mapping[str, Any],
    *,
    digest_invoked: bool,
    tmtb_invoked: bool,
    reused: bool,
) -> dict[str, Any]:
    stored = attempt.get("result") if isinstance(attempt.get("result"), dict) else _blank_result(attempt)
    payload = {
        "schema": SCHEMA,
        "ok": bool(stored.get("ok")),
        "usable": bool(stored.get("usable")),
        "preparation_status": stored.get("preparation_status") or "unresolved",
        "reason": stored.get("reason"),
        "period": attempt.get("period"),
        "started_hkt_date": attempt.get("started_hkt_date"),
        "authoritative_date": stored.get("authoritative_date") or attempt.get("authoritative_date"),
        "execution_id": attempt.get("execution_id"),
        "digest_outcome": stored.get("digest_outcome") or (attempt.get("digest") or {}).get("outcome"),
        "digest_invoked": digest_invoked,
        "tmtb_invoked": tmtb_invoked,
        "reused": reused,
        "emails_count": stored.get("emails_count"),
        "priority_senders": stored.get("priority_senders"),
        "funda": stored.get("funda"),
        "image_backlog": stored.get("image_backlog"),
        "tmtb": stored.get("tmtb"),
        "hashes": stored.get("hashes"),
        "batch_id": stored.get("batch_id"),
    }
    return payload


def _mark_unresolved(attempt: dict[str, Any], reason: str, outcome: str | None = None) -> None:
    attempt["phase"] = "unresolved"
    if outcome is not None:
        attempt["digest"]["outcome"] = outcome
    authoritative = attempt.get("authoritative_date")
    _set_result(
        attempt,
        ok=False,
        usable=False,
        preparation_status="unresolved",
        reason=reason,
        authoritative_date=authoritative,
        digest_outcome=attempt["digest"].get("outcome"),
        emails_count=None,
        priority_senders=None,
        funda=None,
        image_backlog=None,
        tmtb=None,
        hashes=None,
        batch_id=None,
    )


def _confirmed_digest_stdout(child: ChildResult, period: str) -> dict[str, Any] | None:
    if child.timed_out or child.stdout_truncated or child.still_running or child.returncode != 0:
        return None
    doc = _parse_json_object(child.stdout)
    if doc is None or doc.get("ok") is not True or doc.get("period") != period:
        return None
    date_value = _valid_date(doc.get("date"))
    status = doc.get("status")
    if date_value is None or status not in DIGEST_FILE_STATUSES | {DIGEST_EMPTY_STATUS}:
        return None
    return {"date": date_value, "status": str(status), "doc": doc}


_FEISHU_PRODUCTION_SOURCES = frozenset(
    {
        "feishu_mail",
        "feishu_user_only",
        "legacy_gws_plus_feishu_public",
    }
)


def _mail_production_source(mail_bundle: Mapping[str, Any] | None) -> str:
    """Resolve the formal production source from ``mail_bundle`` (never from shadow config)."""
    if not isinstance(mail_bundle, Mapping):
        return "legacy_gws"
    prod = str(mail_bundle.get("production_source") or "").strip()
    if prod:
        return prod
    backend = str(mail_bundle.get("ingest_backend") or "").strip()
    if backend in ("shadow_compare", "shadow_compare_user_only", "legacy_gws", ""):
        return "legacy_gws"
    if backend == "feishu_user_prod_plus_public_shadow":
        return "feishu_user_only"
    return backend


def _attempt_uses_feishu_production(attempt: Mapping[str, Any]) -> bool:
    """True only when the formal production output itself comes from Feishu (not Gmail shadow)."""
    prod = str(attempt.get("mail_production_source") or "").strip()
    return prod in _FEISHU_PRODUCTION_SOURCES


def _vectors_db_path_for_config(config: PrepareConfig) -> Path:
    if config.digest_output_dir is not None:
        return config.digest_output_dir.parent / "vectors.db"
    return config.skill_dir / "vectors.db"


def _doc_requires_batch_commit(attempt: Mapping[str, Any], doc: Mapping[str, Any]) -> bool:
    _ = doc
    return _attempt_uses_feishu_production(attempt)


def _batch_commit_info_ro(
    config: PrepareConfig,
    batch_id: str,
) -> tuple[int, str, str, str] | None:
    """Return ``(rowid, committed_at, date_str, period)`` for a committed ``batch_id``, or ``None``."""
    bid = str(batch_id or "").strip()
    if not bid:
        return None
    db_path = _vectors_db_path_for_config(config)
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        try:
            cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(email_batch_commits)").fetchall()
            }
            if not cols:
                return None
            row = conn.execute(
                "SELECT rowid, committed_at, date_str, period FROM email_batch_commits WHERE batch_id = ?",
                (bid,),
            ).fetchone()
            if row is None:
                return None
            return (
                int(row[0]),
                str(row[1] or ""),
                str(row[2] or "").strip(),
                str(row[3] or "").strip().upper(),
            )
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _batch_commit_verified(
    config: PrepareConfig,
    doc: Mapping[str, Any],
) -> bool:
    """Verify a digest file against the SINGLE persisted ``email_batch_commits`` record in SQLite.

    Does NOT rely on any ``committed`` boolean inside the formal JSON file, and does NOT
    enforce per-execution or personal-account epoch binding on stored research artifacts.
    """
    commit = doc.get("mail_commit")
    if not isinstance(commit, Mapping):
        return False
    batch_id = str(commit.get("batch_id") or "").strip()
    if not batch_id:
        return False
    return _batch_commit_info_ro(config, batch_id) is not None


def _fsync_dir_quiet(dir_path: Path) -> None:
    try:
        dfd = os.open(str(dir_path), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _load_feishu_ingest_module(config: PrepareConfig) -> Any | None:
    try:
        script_dir = str((config.repo_root / "scripts" / "dalton" / "research_runtime" / "scripts").resolve())
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
        import feishu_mail_ingest as fmi  # type: ignore[import-not-found]

        return fmi
    except Exception:
        return None


def _mark_batch_snapshot_published_best_effort(config: PrepareConfig, batch_id: str) -> None:
    bid = str(batch_id or "").strip()
    if not bid:
        return
    db_path = _vectors_db_path_for_config(config)
    if not db_path.is_file():
        return
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(email_batch_commits)").fetchall()}
            if cols and "snapshot_published" in cols:
                conn.execute("UPDATE email_batch_commits SET snapshot_published = 1 WHERE batch_id = ?", (bid,))
                conn.commit()
        finally:
            conn.close()
    except sqlite3.Error:
        pass


def _recover_committed_candidate_for_date(
    config: PrepareConfig,
    date_value: str,
    period: str,
) -> bool:
    """Verify and promote any SQLite-committed candidate snapshot for ``(date_value, period)``.

    Same rule as the digest CLI: with a committed candidate, an undecodable formal snapshot is
    restored from a valid committed ``.last_committed.json``; without one nothing is promoted and
    the file stays as it is.
    """
    directory = config.digest_output_dir
    if directory is None or not directory.is_dir():
        return False
    out_file = _expected_file(directory, _digest_filename(date_value, period))
    backup_path = out_file.with_name(f".{out_file.name}.last_committed.json")
    try:
        cand_paths = sorted(directory.glob(f".{out_file.name}.candidate.*.tmp"))
    except OSError:
        return False

    committed_candidates: list[tuple[tuple[int, str], str, Path, dict[str, Any]]] = []
    for cp in cand_paths:
        try:
            doc, _raw, err = _load_json_file(cp)
        except OSError:
            continue
        if err is not None or doc is None or _emails_ok(doc, date_value, period) is not None:
            continue
        commit = doc.get("mail_commit")
        info = _batch_commit_info_ro(config, str(commit.get("batch_id") or "")) if isinstance(commit, Mapping) else None
        if info is None or (info[2] and info[2] != date_value) or (info[3] and info[3] != period):
            continue
        committed_candidates.append(((info[0], info[1]), cp.name, cp, doc))

    out_is_pure_gmail = False
    out_order: tuple[int, str] | None = None
    out_doc_valid: dict[str, Any] | None = None
    if out_file.exists() or out_file.is_symlink():
        out_doc, _out_raw, out_err = _load_json_file(out_file)
        if out_err == "invalid_json":
            # Restore from the backup only to promote a committed candidate on top of it.
            if not committed_candidates:
                return False
            backup_doc, _b_raw, b_err = _load_json_file(backup_path)
            fmi_backup = _load_feishu_ingest_module(config)
            if (
                b_err is not None
                or fmi_backup is None
                or not fmi_backup.formal_backup_usable(
                    backup_doc,
                    date_str=date_value,
                    period=period,
                    batch_committed=lambda bid: _batch_commit_info_ro(config, bid) is not None,
                )
            ):
                return False
            try:
                _atomic_json(out_file, backup_doc)
            except OSError:
                return False
            out_doc, out_err = backup_doc, None
        if out_err is None and out_doc is not None and _emails_ok(out_doc, date_value, period) is None:
            out_commit = out_doc.get("mail_commit")
            if isinstance(out_commit, Mapping):
                info = _batch_commit_info_ro(config, str(out_commit.get("batch_id") or ""))
                if info is not None:
                    out_order = (info[0], info[1])
                    out_doc_valid = out_doc
            else:
                out_is_pure_gmail = True

    def _mark_pub(doc_obj: Mapping[str, Any] | None) -> None:
        if isinstance(doc_obj, Mapping):
            _mark_batch_snapshot_published_best_effort(
                config, str((doc_obj.get("mail_commit") or {}).get("batch_id") or "")
            )

    if not committed_candidates:
        _mark_pub(out_doc_valid)
        return False
    if out_is_pure_gmail:
        return False

    fmi = _load_feishu_ingest_module(config)
    committed_candidates.sort(key=lambda item: (item[0], item[1]))
    best_order, _best_name, best_cp, best_doc = committed_candidates[-1]
    needs_promote = out_order is None or best_order > out_order
    promoted = False
    used_best_via_replace = False
    active_formal_doc: dict[str, Any] | None = out_doc_valid

    def _merge(base: dict[str, Any], donors: Sequence[Mapping[str, Any] | None]) -> tuple[dict[str, Any], bool]:
        if fmi is not None:
            merged, changed = fmi.merge_missing_emails_into_formal(base, donors)
            return (merged if merged is not None else base), changed
        return base, False

    def _covered(cand: Mapping[str, Any], formal: Mapping[str, Any] | None) -> bool:
        return bool(fmi.candidate_emails_covered_by_formal(cand, formal)) if fmi is not None else False

    if needs_promote:
        donors: list[Mapping[str, Any] | None] = ([out_doc_valid] if out_doc_valid is not None else []) + [
            cand_doc for _o, _n, cp, cand_doc in committed_candidates if cp != best_cp
        ]
        target_doc, did_merge = _merge(best_doc, donors)
        if out_doc_valid is not None:
            try:
                _atomic_json(backup_path, out_doc_valid)
            except OSError:
                pass
        try:
            if did_merge:
                _atomic_json(out_file, target_doc)
            else:
                os.replace(best_cp, out_file)
                used_best_via_replace = True
            _fsync_dir_quiet(directory)
            promoted = True
            active_formal_doc = target_doc
            _mark_pub(target_doc)
            try:
                _atomic_json(backup_path, target_doc)
            except OSError:
                pass
        except OSError:
            promoted = False
    elif out_doc_valid is not None:
        donors = [cand_doc for order, _n, _cp, cand_doc in committed_candidates if out_order is not None and order <= out_order]
        merged_doc, did_merge = _merge(out_doc_valid, donors)
        if did_merge:
            try:
                _atomic_json(backup_path, out_doc_valid)
            except OSError:
                pass
            try:
                _atomic_json(out_file, merged_doc)
                _fsync_dir_quiet(directory)
                promoted = True
                active_formal_doc = merged_doc
                try:
                    _atomic_json(backup_path, merged_doc)
                except OSError:
                    pass
            except OSError:
                pass
        _mark_pub(active_formal_doc)

    for order, _name, cp, cand_doc in committed_candidates:
        if used_best_via_replace and cp == best_cp:
            continue
        if not promoted and (out_order is None or order > out_order or cp == best_cp):
            continue
        if not _covered(cand_doc, active_formal_doc):
            continue
        _mark_pub(cand_doc)
        try:
            cp.unlink(missing_ok=True)
        except OSError:
            pass
    return promoted


def _recover_committed_candidates_for_attempt(
    config: PrepareConfig,
    attempt: Mapping[str, Any],
) -> None:
    if not _attempt_uses_feishu_production(attempt):
        return
    period = str(attempt["period"])
    started = str(attempt["started_hkt_date"])
    _recover_committed_candidate_for_date(config, started, period)
    if attempt.get("may_cross_midnight"):
        _recover_committed_candidate_for_date(config, _next_date(started), period)


def _select_digest(
    config: PrepareConfig,
    attempt: Mapping[str, Any],
    confirmed: dict[str, Any] | None,
    *,
    allow_feishu_recovery: bool = True,
) -> tuple[dict[str, Any] | None, bytes | None, str, str | None]:
    """Return ``(doc, raw, kind, error)``. ``kind`` is file, empty, or error."""

    period = str(attempt["period"])
    use_feishu_checks = allow_feishu_recovery and _attempt_uses_feishu_production(attempt)
    if confirmed is None and use_feishu_checks:
        _recover_committed_candidates_for_attempt(config, attempt)
    if confirmed is not None:
        if confirmed["status"] in DIGEST_FILE_STATUSES:
            directory = config.digest_output_dir
            assert directory is not None
            expected = _expected_file(directory, _digest_filename(confirmed["date"], period))
            if not _confirmed_output_allowed(confirmed["doc"], expected):
                return None, None, "error", "path_mismatch"
        doc, raw, _path, error = _load_digest_file(config, confirmed["date"], period)
        if error == "missing":
            if confirmed["status"] == DIGEST_EMPTY_STATUS:
                return None, None, "empty", None
            return None, None, "error", "invalid"
        if error:
            return None, None, "error", "too_large" if error == "too_large" else "invalid"
        assert doc is not None
        emails = doc.get("emails")
        if confirmed["status"] == DIGEST_EMPTY_STATUS and isinstance(emails, list) and not emails:
            return doc, raw, "empty", None
        if use_feishu_checks and _doc_requires_batch_commit(attempt, doc):
            if not _batch_commit_verified(config, doc):
                return None, None, "error", "uncommitted_mail_batch"
            _mark_batch_snapshot_published_best_effort(
                config, str((doc.get("mail_commit") or {}).get("batch_id") or "")
            )
        return doc, raw, "file", None
    started = str(attempt["started_hkt_date"])
    primary_doc, primary_raw, primary_path, primary_error = _load_digest_file(config, started, period)
    if primary_error not in {None, "missing"}:
        return None, None, "error", "too_large" if primary_error == "too_large" else "invalid"
    secondary: tuple[dict[str, Any], bytes] | None = None
    uncommitted_seen = False
    if attempt.get("may_cross_midnight"):
        next_day = _next_date(started)
        sec_doc, sec_raw, sec_path, sec_error = _load_digest_file(config, next_day, period)
        if sec_error not in {None, "missing"}:
            return None, None, "error", "too_large" if sec_error == "too_large" else "invalid"
        if (
            sec_error is None
            and sec_doc is not None
            and sec_raw is not None
            and sec_path is not None
            and _is_fresh(sec_path, float(attempt["started_unix"]))
        ):
            if use_feishu_checks and _doc_requires_batch_commit(attempt, sec_doc) and not _batch_commit_verified(config, sec_doc):
                uncommitted_seen = True
            else:
                secondary = (sec_doc, sec_raw)
    primary = None
    if (
        primary_error is None
        and primary_doc is not None
        and primary_raw is not None
        and primary_path is not None
        and _is_fresh(primary_path, float(attempt["started_unix"]))
    ):
        if use_feishu_checks and _doc_requires_batch_commit(attempt, primary_doc) and not _batch_commit_verified(config, primary_doc):
            uncommitted_seen = True
        else:
            primary = (primary_doc, primary_raw)
    if primary and secondary:
        return None, None, "error", "ambiguous"
    if primary:
        if use_feishu_checks and isinstance(primary[0].get("mail_commit"), Mapping):
            _mark_batch_snapshot_published_best_effort(
                config, str((primary[0].get("mail_commit") or {}).get("batch_id") or "")
            )
        return primary[0], primary[1], "file", None
    if secondary:
        if use_feishu_checks and isinstance(secondary[0].get("mail_commit"), Mapping):
            _mark_batch_snapshot_published_best_effort(
                config, str((secondary[0].get("mail_commit") or {}).get("batch_id") or "")
            )
        return secondary[0], secondary[1], "file", None
    if uncommitted_seen:
        return None, None, "error", "uncommitted_mail_batch"
    if primary_path is not None and primary_error == "missing":
        return None, None, "error", "missing"
    return None, None, "error", "missing"


def _accept_mail_metadata(
    attempt: dict[str, Any],
    *,
    outcome: str,
    authoritative_date: str,
    emails: list[dict[str, Any]],
    funda_ingestion: object,
    image_ingestion: object,
) -> None:
    attempt["authoritative_date"] = authoritative_date
    attempt["digest"]["outcome"] = outcome
    attempt["phase"] = "digest_finished"
    attempt["mail"] = {
        "emails_count": len(emails),
        "priority_senders": _priority_presence(emails),
        "funda": _funda_metadata(emails, funda_ingestion),
        "image_backlog": _image_backlog(image_ingestion),
    }
    _write_date_index(attempt)


def _write_date_index(attempt: Mapping[str, Any]) -> None:
    # The caller passes state through the attempt only via a side channel set below.
    state_root = attempt.get("_state_root")
    if not isinstance(state_root, Path):
        return
    authoritative = attempt.get("authoritative_date")
    if not isinstance(authoritative, str):
        return
    payload = {
        "schema": SCHEMA,
        "period": attempt["period"],
        "started_hkt_date": attempt["started_hkt_date"],
        "authoritative_date": authoritative,
        "execution_id": attempt["execution_id"],
    }
    _atomic_json(_index_path(state_root, attempt["period"], authoritative), payload)
    _atomic_json(
        state_root / "associations" / attempt["period"] / f"{attempt['started_hkt_date']}.json",
        payload,
    )


def _attach_state(attempt: dict[str, Any], state_root: Path) -> dict[str, Any]:
    attempt["_state_root"] = state_root
    return attempt


def _persist(state_root: Path, attempt: dict[str, Any]) -> None:
    """Write the attempt without in-memory mail bodies, source bytes, or paths."""

    saved = {key: attempt.pop(key) for key in _RUNTIME_KEYS if key in attempt}
    try:
        _save_attempt(state_root, attempt)
    finally:
        attempt.update(saved)


def _child_env(config: PrepareConfig, env_builder: NonarchiveEnvBuilder) -> dict[str, str]:
    return env_builder(
        None,
        allow_keys=("GEMINI_API_KEY",),
        repo_root=config.repo_root,
    )


DEFAULT_SHADOW_SCAN_TIMEOUT_SECONDS = 120.0
SHADOW_SUBPROCESS_TIMEOUT_GRACE_SECONDS = 15.0
# Keep host shadow subprocess ceiling (540 + 15 = 555s) strictly below backend
# _SHADOW_HTTP_TIMEOUT_S (600s) so prepare never returns early and detaches shadow.
MAX_SHADOW_SCAN_TIMEOUT_SECONDS = 540.0
DEFAULT_SHADOW_SUBPROCESS_TIMEOUT_SECONDS = (
    DEFAULT_SHADOW_SCAN_TIMEOUT_SECONDS + SHADOW_SUBPROCESS_TIMEOUT_GRACE_SECONDS
)


def _read_config_shadow_scan_timeout_seconds(config: PrepareConfig | None) -> float | None:
    """Read ``feishu_mail.shadow_scan_timeout_seconds`` from config.json."""
    if config is None:
        return None
    candidates: list[Path] = []
    data_root = _research_data_root_for_config(config)
    if data_root is not None:
        candidates.append(data_root / "config" / "config.json")
    candidates.append(config.skill_dir / "config.json")
    for path in candidates:
        try:
            if not path.is_file():
                continue
            doc = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(doc, Mapping):
            continue
        fcfg = doc.get("feishu_mail")
        if not isinstance(fcfg, Mapping):
            return None
        cfg_raw = fcfg.get("shadow_scan_timeout_seconds")
        if cfg_raw is not None and not isinstance(cfg_raw, bool):
            try:
                val = float(cfg_raw)
                if val > 0:
                    return val
            except (TypeError, ValueError):
                pass
        return None
    return None


def _resolve_shadow_scan_timeout_seconds(config: PrepareConfig | None = None) -> float:
    max_scan = MAX_SHADOW_SCAN_TIMEOUT_SECONDS
    raw = str(os.environ.get("MARKET_DIGEST_SHADOW_SCAN_TIMEOUT_SECONDS") or "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return min(max_scan, max(1.0, val))
        except ValueError:
            pass
    cfg_val = _read_config_shadow_scan_timeout_seconds(config)
    if cfg_val is not None:
        return min(max_scan, max(1.0, cfg_val))
    return DEFAULT_SHADOW_SCAN_TIMEOUT_SECONDS


def _shadow_subprocess_timeout_seconds(
    config: PrepareConfig | None = None,
    *,
    scan_timeout_seconds: float | None = None,
) -> float:
    scan_s = (
        min(MAX_SHADOW_SCAN_TIMEOUT_SECONDS, max(1.0, float(scan_timeout_seconds)))
        if scan_timeout_seconds is not None
        else _resolve_shadow_scan_timeout_seconds(config)
    )
    max_subprocess = MAX_SHADOW_SCAN_TIMEOUT_SECONDS + SHADOW_SUBPROCESS_TIMEOUT_GRACE_SECONDS
    return min(max_subprocess, max(5.0, scan_s + SHADOW_SUBPROCESS_TIMEOUT_GRACE_SECONDS))


def _digest_argv(
    config: PrepareConfig,
    period: str,
    *,
    use_mail_proxy_stdin: bool = False,
) -> list[str]:
    script = (config.skill_dir / "scripts" / "market_digest_cli.py").resolve()
    argv = [str(config.python_executable), str(script), "--json", "digest", "--period", period]
    if use_mail_proxy_stdin:
        argv.append("--mail-proxy-stdin")
        if config.state_root:
            argv.extend(["--inputs-state-root", str(config.state_root)])
    return argv


def _shadow_compare_argv(
    config: PrepareConfig,
    period: str,
    date_value: str,
    *,
    formal_digest_path: Path | None = None,
    formal_empty_shift: bool = False,
    formal_coverage: Mapping[str, Any] | None = None,
    shadow_timeout_seconds: float | None = None,
) -> list[str]:
    script = (config.skill_dir / "scripts" / "market_digest_cli.py").resolve()
    argv = [
        str(config.python_executable),
        str(script),
        "--json",
        "shadow-compare",
        "--period",
        period,
        "--date",
        date_value,
        "--mail-proxy-stdin",
    ]
    if formal_digest_path is not None:
        argv.extend(["--formal-digest-file", str(formal_digest_path)])
    elif formal_empty_shift:
        argv.append("--formal-empty-shift")
    if isinstance(formal_coverage, Mapping):
        argv.extend(["--formal-coverage-json", json.dumps(dict(formal_coverage), ensure_ascii=False)])
    if config.state_root:
        argv.extend(["--inputs-state-root", str(config.state_root)])
    if shadow_timeout_seconds is not None:
        argv.extend(["--shadow-timeout-seconds", str(float(shadow_timeout_seconds))])
    return argv


def _tmtb_argv(config: PrepareConfig, date_value: str, period: str) -> list[str]:
    return [
        str(config.python_executable),
        str(config.tmtb_script),
        "--json",
        "sync",
        "--date",
        date_value,
        "--period",
        period,
    ]


def _note_digest_spawn(state_root: Path, attempt: dict[str, Any], pid: int) -> None:
    attempt["digest"]["pid"] = pid
    attempt["digest"]["spawned"] = True
    attempt["digest"]["still_running"] = True
    _persist(state_root, attempt)


def _note_tmtb_spawn(state_root: Path, attempt: dict[str, Any], pid: int) -> None:
    attempt["tmtb"]["pid"] = pid
    attempt["tmtb"]["spawned"] = True
    attempt["tmtb"]["still_running"] = True
    _persist(state_root, attempt)


def _clear_dead_pid(section: dict[str, Any]) -> None:
    pid = section.get("pid")
    if isinstance(pid, int) and not _pid_alive(pid):
        section["pid"] = None
        section["still_running"] = False


def _apply_child_finished(section: dict[str, Any], child: ChildResult) -> None:
    section["returncode"] = child.returncode
    section["timed_out"] = child.timed_out
    section["still_running"] = child.still_running
    if child.still_running:
        section["pid"] = child.pid
    else:
        section["pid"] = None


def _new_attempt(
    config: PrepareConfig,
    period: str,
    started: str,
    now: datetime,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "execution_id": uuid.uuid4().hex,
        "period": period,
        "started_hkt_date": started,
        "started_unix": time.time(),
        "may_cross_midnight": _may_cross_midnight(now, config.timeout_seconds),
        "authoritative_date": None,
        "phase": "digest_claimed",
        "digest": {
            "claimed": True,
            "spawned": False,
            "still_running": False,
            "pid": None,
            "outcome": None,
            "timed_out": False,
            "returncode": None,
        },
        "tmtb": {
            "claimed": False,
            "spawned": False,
            "still_running": False,
            "pid": None,
            "outcome": None,
        },
        "mail": None,
        "result": None,
    }


def _covering_attempt(state_root: Path, period: str, started: str) -> dict[str, Any] | None:
    direct = _load_state_json(_attempt_path(state_root, period, started), MAX_ATTEMPT_BYTES)
    if direct is not None:
        return direct
    index = _load_state_json(_index_path(state_root, period, started), MAX_ATTEMPT_BYTES)
    if index is not None:
        owner_date = _valid_date(index.get("started_hkt_date"))
        if owner_date is not None:
            owner = _load_state_json(_attempt_path(state_root, period, owner_date), MAX_ATTEMPT_BYTES)
            if owner is not None:
                return owner
    previous = _load_state_json(
        _attempt_path(state_root, period, _previous_date(started)),
        MAX_ATTEMPT_BYTES,
    )
    if previous is None or not previous.get("may_cross_midnight"):
        return None
    if not (previous.get("digest") or {}).get("claimed"):
        return None
    authoritative = previous.get("authoritative_date")
    if previous.get("phase") != "complete":
        return previous
    if authoritative == started:
        return previous
    return None


def _feishu_attempt_has_live_digest(attempt: Mapping[str, Any]) -> bool:
    """Return True iff ``attempt`` has a ``still_running`` digest child whose PID is still alive."""
    digest_obj = attempt.get("digest")
    if not isinstance(digest_obj, Mapping) or not digest_obj.get("still_running"):
        return False
    pid = digest_obj.get("pid")
    if isinstance(pid, int):
        return _pid_alive(pid)
    return True


def _reconcile_running_digests(
    state_root: Path,
    period: str,
    *,
    caller_is_feishu_prod: bool = False,
) -> dict[str, Any] | None:
    for attempt in _iter_attempts(state_root, period):
        if _is_incompatible_incomplete_feishu_attempt(
            attempt, caller_is_feishu_prod=caller_is_feishu_prod
        ):
            # Do not mutate or recover an incomplete Feishu attempt in Gmail mode.
            # If its digest child PID is still alive, wait for it to exit rather than
            # launching a parallel Gmail write against the same formal digest path;
            # once the PID is dead, ignore it so Gmail starts cleanly.
            if _feishu_attempt_has_live_digest(attempt):
                public = _public_from_attempt(
                    attempt, digest_invoked=False, tmtb_invoked=False, reused=False
                )
                public["ok"] = False
                public["usable"] = False
                public["preparation_status"] = "unresolved"
                public["reason"] = "digest_child_may_still_be_running"
                return public
            continue
        digest = attempt.get("digest")
        if not isinstance(digest, dict) or not digest.get("still_running"):
            continue
        _attach_state(attempt, state_root)
        _clear_dead_pid(digest)
        if digest.get("still_running"):
            _mark_unresolved(attempt, "digest_child_may_still_be_running", outcome="still_running")
            _persist(state_root, attempt)
            return _public_from_attempt(attempt, digest_invoked=False, tmtb_invoked=False, reused=False)
        _persist(state_root, attempt)
    return None


def _invoke(
    config: PrepareConfig,
    runner: JsonCommandRunner,
    argv: list[str],
    child_env: Mapping[str, str],
    on_spawn: Callable[[int], None],
    *,
    input_bytes: bytes | None = None,
    timeout_seconds: float | None = None,
) -> ChildResult:
    kwargs: dict[str, Any] = {
        "env": dict(child_env),
        "timeout_seconds": config.timeout_seconds if timeout_seconds is None else float(timeout_seconds),
        "stdout_limit_bytes": config.stdout_limit_bytes,
        "stderr_limit_bytes": config.stderr_limit_bytes,
        "on_spawn": on_spawn,
    }
    if input_bytes is not None:
        kwargs["input_bytes"] = input_bytes
    return runner(argv, **kwargs)


def _capture_digest(
    config: PrepareConfig,
    state_root: Path,
    attempt: dict[str, Any],
    child: ChildResult,
) -> str:
    """Record digest outcome. Returns ``ready`` or ``stop``."""

    _apply_child_finished(attempt["digest"], child)
    if child.still_running:
        _mark_unresolved(attempt, "digest_child_may_still_be_running", outcome="still_running")
        _persist(state_root, attempt)
        return "stop"
    confirmed = _confirmed_digest_stdout(child, attempt["period"])
    doc, raw, kind, error = _select_digest(config, attempt, confirmed)
    if error == "ambiguous":
        _mark_unresolved(attempt, "digest_ambiguous_output", outcome="ambiguous")
        _persist(state_root, attempt)
        return "stop"
    if error == "path_mismatch":
        _mark_unresolved(attempt, "digest_output_path_mismatch", outcome="path_mismatch")
        _persist(state_root, attempt)
        return "stop"
    if error == "too_large":
        _mark_unresolved(attempt, "digest_output_too_large", outcome="too_large")
        _persist(state_root, attempt)
        return "stop"
    if error == "uncommitted_mail_batch":
        _mark_unresolved(attempt, "uncommitted_mail_batch", outcome="uncommitted_mail_batch")
        _persist(state_root, attempt)
        return "stop"
    if kind == "file" and doc is not None:
        outcome = "recovered"
        sanitized_fetch = None
        if confirmed is not None and confirmed["date"] == doc.get("date"):
            outcome = str(confirmed["status"])
            if outcome == "already_fetched":
                outcome = "reused_existing"
            sanitized_fetch = _sanitize_mail_fetch(confirmed["doc"].get("mail_fetch"))
        emails = list(doc["emails"])
        if outcome == DIGEST_EMPTY_STATUS and emails:
            outcome = "recovered"
        _accept_mail_metadata(
            attempt,
            outcome=outcome,
            authoritative_date=str(doc["date"]),
            emails=emails,
            funda_ingestion=doc.get("funda_ingestion"),
            image_ingestion=doc.get("image_ingestion"),
        )
        if sanitized_fetch is not None:
            attempt["digest"]["mail_fetch"] = sanitized_fetch
        else:
            attempt["digest"].pop("mail_fetch", None)
        attempt["_digest_doc"] = doc
        attempt["_digest_raw"] = raw
        _write_date_index(attempt)
        _persist(state_root, attempt)
        return "ready"
    if kind == "empty" and confirmed is not None:
        source = confirmed["doc"]
        _accept_mail_metadata(
            attempt,
            outcome=DIGEST_EMPTY_STATUS,
            authoritative_date=confirmed["date"],
            emails=[],
            funda_ingestion=source.get("funda_ingestion"),
            image_ingestion=source.get("image_ingestion"),
        )
        sanitized_fetch = _sanitize_mail_fetch(source.get("mail_fetch"))
        if sanitized_fetch is not None:
            attempt["digest"]["mail_fetch"] = sanitized_fetch
        attempt["_digest_doc"] = None
        attempt["_digest_raw"] = None
        _write_date_index(attempt)
        _persist(state_root, attempt)
        return "ready"
    parsed = _parse_json_object(child.stdout)
    if error == "invalid":
        _mark_unresolved(attempt, "digest_invalid_output", outcome="invalid_output")
    elif child.timed_out:
        _mark_unresolved(attempt, "digest_timeout_no_output", outcome="timeout")
    elif parsed is not None and parsed.get("ok") is False:
        _mark_unresolved(attempt, "digest_failed", outcome="failed")
    else:
        _mark_unresolved(attempt, "digest_no_output", outcome="no_output")
    _persist(state_root, attempt)
    return "stop"


def _supplied_batch_conflicts(doc: Mapping[str, Any], period: str, date_value: str) -> bool:
    """True when stdout names a different batch. Omitted date and period do not conflict."""

    supplied_period = doc.get("period")
    supplied_date = doc.get("date")
    if supplied_period is not None and supplied_period != period:
        return True
    return supplied_date is not None and supplied_date != date_value


def _explicit_unavailable_stdout(child: ChildResult | None) -> dict[str, Any] | None:
    """Reference unavailable stdout: ok false, status alphaengine_unavailable, no hint copy."""

    if child is None or child.timed_out or child.stdout_truncated or child.still_running:
        return None
    doc = _parse_json_object(child.stdout)
    if doc is None or doc.get("ok") is not False or doc.get("status") != TMTB_UNAVAILABLE:
        return None
    return doc


def _confirmed_tmtb_stdout(child: ChildResult, period: str, date_value: str) -> dict[str, Any] | None:
    if child.timed_out or child.stdout_truncated or child.still_running:
        return None
    doc = _parse_json_object(child.stdout)
    if doc is None:
        return None
    status = doc.get("status")
    if status == TMTB_UNAVAILABLE and doc.get("ok") is False:
        if _supplied_batch_conflicts(doc, period, date_value):
            return None
        return doc
    if doc.get("period") != period or doc.get("date") != date_value:
        return None
    if child.returncode not in {0, None} and status != TMTB_UNAVAILABLE:
        if status not in TMTB_STATUSES:
            return None
    if status not in TMTB_STATUSES and status != TMTB_UNAVAILABLE:
        return None
    return doc


def _tmtb_metadata(
    *,
    status: str,
    docs: list[dict[str, Any]],
    pending: list[Any],
    quota_hit: bool,
    failure_count: int,
    new_count: int | None,
    degraded: bool,
    reason: str | None,
) -> dict[str, Any]:
    return {
        "status": status,
        "count": len(docs),
        "new_count": new_count,
        "pending_snippets_count": len(pending),
        "quota_hit": quota_hit,
        "failure_count": failure_count,
        "degraded": degraded,
        "reason": reason,
        "summary_only": bool(quota_hit and pending),
    }


def _names_expected_output(reported: str, expected: Path) -> bool:
    """True when ``reported`` names ``expected`` and no other file.

    The reported string is not opened. Directory identity accepts only the
    configured directory, including a path prefix that is the same directory.
    """

    if not reported or "\x00" in reported or "\n" in reported:
        return False
    candidate = Path(reported)
    if not candidate.is_absolute() or candidate.name != expected.name:
        return False
    if os.path.normpath(reported) == os.path.normpath(str(expected)):
        return True
    parent = candidate.parent
    try:
        if not parent.is_dir():
            return False
        return os.path.samefile(parent, expected.parent)
    except OSError:
        return False


def _confirmed_output_allowed(stdout: Mapping[str, Any], expected: Path) -> bool:
    """A missing output_file still means the expected path. Any other path does not."""

    if "output_file" not in stdout or stdout.get("output_file") is None:
        return True
    reported = stdout.get("output_file")
    return isinstance(reported, str) and _names_expected_output(reported, expected)


def _reported_output_matches(stdout: Mapping[str, Any] | None, expected: Path | None) -> bool:
    if stdout is None or expected is None:
        return False
    reported = stdout.get("output_file")
    return isinstance(reported, str) and bool(reported) and reported == str(expected)


def _assign_tmtb(
    attempt: dict[str, Any],
    *,
    date_value: str,
    period: str,
    status: str,
    docs: list[dict[str, Any]],
    pending: list[Any],
    source_raw: bytes | None,
    quota_hit: bool,
    failure_count: int,
    new_count: int | None,
    degraded: bool,
    reason: str | None,
    summary_only: bool,
) -> None:
    meta = _tmtb_metadata(
        status=status,
        docs=docs,
        pending=pending,
        quota_hit=quota_hit,
        failure_count=failure_count,
        new_count=new_count,
        degraded=degraded,
        reason=reason,
    )
    meta["summary_only"] = summary_only
    attempt["tmtb"]["outcome"] = status
    attempt["tmtb"]["record"] = _durable_tmtb_record(meta)
    attempt["_tmtb_snapshot"] = {
        "date": date_value,
        "period": period,
        "status": status,
        "ok": not degraded,
        "quota_hit": quota_hit,
        "docs": docs,
        "pending_snippets": pending,
        "failure_count": failure_count,
        "new_count": new_count,
        "degraded": degraded,
        "reason": reason,
        "summary_only": summary_only,
    }
    attempt["_tmtb_source"] = source_raw
    attempt["_tmtb_meta"] = meta


def _durable_tmtb_record(meta: Mapping[str, Any]) -> dict[str, Any]:
    """Sanitized TMTB facts. No docs, snippets, stdout, or failure objects."""

    reason = meta.get("reason")
    if reason is not None:
        reason = _short_text(reason)
    status = meta.get("status")
    status_text = ""
    if isinstance(status, str):
        status_text = "".join(ch for ch in status if ch.isalnum() or ch == "_")[:_STATUS_TEXT_LIMIT]
    new_count = meta.get("new_count")
    if isinstance(new_count, bool) or not isinstance(new_count, int):
        new_count = None

    def _count(name: str) -> int:
        value = meta.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return 0
        return value

    return {
        "status": status_text or "unresolved_no_output",
        "count": _count("count"),
        "new_count": new_count,
        "pending_snippets_count": _count("pending_snippets_count"),
        "quota_hit": bool(meta.get("quota_hit")),
        "failure_count": _count("failure_count"),
        "degraded": bool(meta.get("degraded")),
        "reason": reason,
        "summary_only": bool(meta.get("summary_only")),
    }


def _load_tmtb_record(attempt: Mapping[str, Any]) -> dict[str, Any] | None:
    tmtb = attempt.get("tmtb")
    if not isinstance(tmtb, dict):
        return None
    raw = tmtb.get("record")
    if not isinstance(raw, dict):
        return None
    status = raw.get("status")
    if not isinstance(status, str) or not status or len(status) > _STATUS_TEXT_LIMIT:
        return None
    if not all(ch.isalnum() or ch == "_" for ch in status):
        return None
    count = raw.get("count")
    pending_count = raw.get("pending_snippets_count")
    failure_count = raw.get("failure_count")
    if any(isinstance(item, bool) or not isinstance(item, int) or item < 0 for item in (count, pending_count, failure_count)):
        return None
    new_count = raw.get("new_count")
    if new_count is not None and (isinstance(new_count, bool) or not isinstance(new_count, int)):
        return None
    reason = raw.get("reason")
    if reason is not None and (not isinstance(reason, str) or len(reason) > _STATUS_TEXT_LIMIT or "\n" in reason):
        return None
    for flag in ("quota_hit", "degraded", "summary_only"):
        if not isinstance(raw.get(flag), bool):
            return None
    return {
        "status": status,
        "count": count,
        "new_count": new_count,
        "pending_snippets_count": pending_count,
        "quota_hit": raw["quota_hit"],
        "failure_count": failure_count,
        "degraded": raw["degraded"],
        "reason": reason,
        "summary_only": raw["summary_only"],
    }


def _restore_tmtb_inputs(
    config: PrepareConfig,
    date_value: str,
    period: str,
    record: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[Any], bytes | None]:
    status = record.get("status")
    if status in {TMTB_UNAVAILABLE, "timeout", "unresolved_no_output"}:
        return [], [], None
    if int(record.get("count") or 0) == 0 and int(record.get("pending_snippets_count") or 0) == 0:
        return [], [], None
    loaded_doc, loaded_raw, _path, error = _load_tmtb_file(config, date_value, period)
    if error is not None or loaded_doc is None:
        return [], [], None
    raw_docs = loaded_doc.get("docs")
    raw_pending = loaded_doc.get("pending_snippets")
    docs = [item for item in raw_docs if isinstance(item, dict)] if isinstance(raw_docs, list) else []
    pending = list(raw_pending) if isinstance(raw_pending, list) else []
    return docs, pending, loaded_raw


def _restored_tmtb_matches(record: Mapping[str, Any], docs: list[Any], pending: list[Any]) -> bool:
    """Empty recorded input may restore empty. A nonempty record must match both lengths."""

    count = record.get("count")
    pending_count = record.get("pending_snippets_count")
    if isinstance(count, bool) or not isinstance(count, int):
        return False
    if isinstance(pending_count, bool) or not isinstance(pending_count, int):
        return False
    if count == 0 and pending_count == 0:
        return True
    return len(docs) == count and len(pending) == pending_count


def _capture_tmtb(
    config: PrepareConfig,
    state_root: Path,
    attempt: dict[str, Any],
    child: ChildResult | None,
) -> str:
    """Record one TMTB result. Returns ``ready`` when that result is terminal.

    A validated expected file is adopted for ``new_docs`` and ``reused_existing``
    even when it is older than this claim. ``no_new_docs`` adopts a file only
    when it is fresh or stdout names that exact path. ``alphaengine_unavailable``
    never copies a file, including a fresh one. Reported paths are compared, never opened.
    Sanitized outcome facts are stored on the attempt before snapshots so a
    crash in that window can reuse them without another TMTB call. A fresh file
    with no confirmed stdout and no confirmed prior outcome stays ``unconfirmed``
    and degraded, including invalid or truncated stdout. A nonempty
    durable record that cannot be restored to the same counts is left unchanged.
    """

    date_value = str(attempt["authoritative_date"])
    period = str(attempt["period"])
    if child is not None:
        _apply_child_finished(attempt["tmtb"], child)
        if child.still_running:
            attempt["phase"] = "tmtb_claimed"
            _set_result(
                attempt,
                ok=False,
                usable=False,
                preparation_status="unresolved",
                reason="tmtb_child_may_still_be_running",
                authoritative_date=date_value,
                digest_outcome=attempt["digest"].get("outcome"),
                emails_count=(attempt.get("mail") or {}).get("emails_count"),
                priority_senders=(attempt.get("mail") or {}).get("priority_senders"),
                funda=(attempt.get("mail") or {}).get("funda"),
                image_backlog=(attempt.get("mail") or {}).get("image_backlog"),
            )
            _persist(state_root, attempt)
            return "stop"
    if child is None:
        saved = _load_tmtb_record(attempt)
        if saved is not None:
            docs, pending, source_raw = _restore_tmtb_inputs(config, date_value, period, saved)
            if not _restored_tmtb_matches(saved, docs, pending):
                mail = attempt.get("mail") if isinstance(attempt.get("mail"), dict) else {}
                _set_result(
                    attempt,
                    ok=False,
                    usable=False,
                    preparation_status="unresolved",
                    reason="tmtb_input_not_restored",
                    authoritative_date=date_value,
                    digest_outcome=attempt["digest"].get("outcome"),
                    emails_count=mail.get("emails_count"),
                    priority_senders=mail.get("priority_senders"),
                    funda=mail.get("funda"),
                    image_backlog=mail.get("image_backlog"),
                    tmtb=saved,
                    hashes=None,
                    batch_id=None,
                )
                _persist(state_root, attempt)
                return "stop"
            new_count = saved.get("new_count")
            _assign_tmtb(
                attempt,
                date_value=date_value,
                period=period,
                status=str(saved["status"]),
                docs=docs,
                pending=pending,
                source_raw=source_raw,
                quota_hit=bool(saved["quota_hit"]),
                failure_count=int(saved["failure_count"]),
                new_count=new_count if isinstance(new_count, int) and not isinstance(new_count, bool) else None,
                degraded=bool(saved["degraded"]),
                reason=saved["reason"] if isinstance(saved["reason"], str) else None,
                summary_only=bool(saved["summary_only"]),
            )
            _persist(state_root, attempt)
            return "ready"
    stdout = _confirmed_tmtb_stdout(child, period, date_value) if child is not None else None
    explicit_unavailable = _explicit_unavailable_stdout(child)
    identity_conflict = bool(
        explicit_unavailable is not None
        and _supplied_batch_conflicts(explicit_unavailable, period, date_value)
    )
    loaded_doc, loaded_raw, loaded_path, loaded_error = _load_tmtb_file(config, date_value, period)
    claimed_unix = float(attempt.get("tmtb_claimed_unix") or attempt["started_unix"])
    file_ok = loaded_error is None and loaded_doc is not None and loaded_path is not None
    fresh = bool(file_ok and loaded_path is not None and _is_fresh(loaded_path, claimed_unix))
    status_name = stdout.get("status") if stdout is not None and isinstance(stdout.get("status"), str) else None
    matched = _reported_output_matches(stdout, loaded_path)
    prior = attempt["tmtb"].get("outcome")
    prior_name = prior if isinstance(prior, str) else None
    use_file = False
    if file_ok and status_name != TMTB_UNAVAILABLE and not identity_conflict:
        if status_name in {"new_docs", "reused_existing"}:
            use_file = True
        elif status_name == "no_new_docs" and (fresh or matched):
            use_file = True
        elif status_name is None and fresh:
            use_file = True
        elif (
            child is None
            and prior_name in {"new_docs", "reused_existing", "recovered", "recovered_after_timeout"}
        ):
            use_file = True
    if status_name == TMTB_UNAVAILABLE or identity_conflict:
        use_file = False
    docs: list[dict[str, Any]] = []
    pending: list[Any] = []
    source_raw: bytes | None = None
    if use_file and loaded_doc is not None:
        raw_docs = loaded_doc.get("docs")
        raw_pending = loaded_doc.get("pending_snippets")
        docs = list(raw_docs) if isinstance(raw_docs, list) else []
        pending = list(raw_pending) if isinstance(raw_pending, list) else []
        source_raw = loaded_raw
    quota_hit = False
    failure_count = 0
    new_count: int | None = None
    if stdout is not None:
        quota_hit = bool(stdout.get("quota_hit"))
        failures = stdout.get("failures")
        if isinstance(failures, list):
            failure_count = len(failures)
        raw_new = stdout.get("new_count")
        if isinstance(raw_new, int) and not isinstance(raw_new, bool):
            new_count = raw_new
    elif use_file and loaded_doc is not None and bool(loaded_doc.get("quota_hit")):
        quota_hit = True
    degraded = False
    reason: str | None = None
    if identity_conflict:
        status = "tmtb_identity_conflict"
        degraded = True
        reason = "tmtb_identity_conflict"
        docs = []
        pending = []
        source_raw = None
        quota_hit = False
        failure_count = 0
        new_count = None
    elif status_name == TMTB_UNAVAILABLE:
        status = TMTB_UNAVAILABLE
        degraded = True
        reason = TMTB_UNAVAILABLE
        docs = []
        pending = []
        source_raw = None
        quota_hit = False
    elif child is not None and child.timed_out:
        status = "recovered_after_timeout" if use_file else "timeout"
        degraded = True
        reason = "timeout"
        if not use_file:
            docs = []
            pending = []
            source_raw = None
    elif status_name in {"new_docs", "reused_existing"} and not use_file:
        status = status_name
        degraded = True
        reason = "output_missing"
        docs = []
        pending = []
        source_raw = None
    elif status_name is not None:
        status = status_name
        if not use_file:
            docs = []
            pending = []
            source_raw = None
        if quota_hit or failure_count or (stdout is not None and stdout.get("ok") is False):
            degraded = True
            if quota_hit:
                reason = "quota"
            elif failure_count:
                reason = "partial"
            else:
                reason = "failed"
    elif use_file:
        confirmed_prior = prior_name in {"recovered", "recovered_after_timeout", "new_docs", "reused_existing"}
        if not confirmed_prior:
            status = "unconfirmed"
            degraded = True
            reason = "unconfirmed"
            quota_hit = False
            failure_count = 0
            new_count = None
        else:
            status = prior_name
            if status == "recovered_after_timeout":
                degraded = True
                reason = "timeout"
            elif quota_hit:
                degraded = True
                reason = "quota"
    else:
        kept = prior_name if prior_name in {"timeout", "no_new_docs", TMTB_UNAVAILABLE, "unresolved_no_output"} else None
        status = kept or "unresolved_no_output"
        degraded = status != "no_new_docs"
        reason = None if status == "no_new_docs" else status
        docs = []
        pending = []
        source_raw = None
    if status == "unconfirmed":
        summary_only = False
    else:
        summary_only = bool(pending) and (quota_hit or stdout is None)
    _assign_tmtb(
        attempt,
        date_value=date_value,
        period=period,
        status=status,
        docs=docs,
        pending=pending,
        source_raw=source_raw,
        quota_hit=quota_hit,
        failure_count=failure_count,
        new_count=new_count,
        degraded=degraded,
        reason=reason,
        summary_only=summary_only,
    )
    _persist(state_root, attempt)
    return "ready"


def _write_snapshots(state_root: Path, attempt: dict[str, Any]) -> dict[str, Any]:
    authoritative = str(attempt["authoritative_date"])
    period = str(attempt["period"])
    directory = _batch_dir(state_root, period, authoritative)
    emails_doc = attempt.get("_digest_doc")
    emails: list[Any]
    if isinstance(emails_doc, dict) and isinstance(emails_doc.get("emails"), list):
        emails = list(emails_doc["emails"])
    elif attempt["digest"].get("outcome") == DIGEST_EMPTY_STATUS:
        emails = []
    else:
        emails = []
    emails_bytes = (json.dumps(emails, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmtb_snapshot = attempt.get("_tmtb_snapshot")
    if not isinstance(tmtb_snapshot, dict):
        tmtb_snapshot = {
            "date": authoritative,
            "period": period,
            "status": attempt["tmtb"].get("outcome"),
            "docs": [],
            "pending_snippets": [],
        }
    tmtb_bytes = (json.dumps(tmtb_snapshot, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _atomic_write_bytes(directory / "emails.json", emails_bytes)
    _atomic_write_bytes(directory / "tmtb.json", tmtb_bytes)
    digest_raw = attempt.get("_digest_raw")
    digest_hash = None
    if isinstance(digest_raw, bytes):
        _atomic_write_bytes(directory / "digest_source.json", digest_raw)
        digest_hash = _sha256_bytes(digest_raw)
    tmtb_source = attempt.get("_tmtb_source")
    tmtb_source_hash = None
    if isinstance(tmtb_source, bytes):
        _atomic_write_bytes(directory / "tmtb_source.json", tmtb_source)
        tmtb_source_hash = _sha256_bytes(tmtb_source)
    parts = [("emails", emails_bytes), ("tmtb", tmtb_bytes)]
    if isinstance(digest_raw, bytes):
        parts.append(("digest_source", digest_raw))
    if isinstance(tmtb_source, bytes):
        parts.append(("tmtb_source", tmtb_source))
    hashes = {
        "input_sha256": _combined_hash(parts),
        "emails_sha256": _sha256_bytes(emails_bytes),
        "tmtb_sha256": _sha256_bytes(tmtb_bytes),
        "digest_source_sha256": digest_hash,
        "tmtb_source_sha256": tmtb_source_hash,
    }
    mail = attempt.get("mail") or {}
    meta = attempt.get("_tmtb_meta") or {}
    degraded = bool(meta.get("degraded"))
    preparation_status = "ready_degraded" if degraded else "ready"
    manifest = {
        "schema": SCHEMA,
        "execution_id": attempt["execution_id"],
        "period": period,
        "started_hkt_date": attempt["started_hkt_date"],
        "authoritative_date": authoritative,
        "preparation_status": preparation_status,
        "digest_outcome": attempt["digest"].get("outcome"),
        "emails_count": mail.get("emails_count"),
        "priority_senders": mail.get("priority_senders"),
        "funda": mail.get("funda"),
        "image_backlog": mail.get("image_backlog"),
        "tmtb": meta,
        "hashes": hashes,
    }
    _atomic_json(directory / "manifest.json", manifest)
    _set_result(
        attempt,
        ok=True,
        usable=True,
        preparation_status=preparation_status,
        reason=meta.get("reason"),
        authoritative_date=authoritative,
        digest_outcome=attempt["digest"].get("outcome"),
        emails_count=mail.get("emails_count"),
        priority_senders=mail.get("priority_senders"),
        funda=mail.get("funda"),
        image_backlog=mail.get("image_backlog"),
        tmtb=meta,
        hashes=hashes,
        batch_id=f"{period}/{authoritative}",
    )
    attempt["phase"] = "complete"
    return hashes


def _resolve_authoritative_date(
    attempt: Mapping[str, Any],
    result: Mapping[str, Any],
) -> tuple[str | None, str | None]:
    """Return ``(authoritative_date, error_reason)``, rejecting any conflict or malformed date."""
    raw_attempt = attempt.get("authoritative_date")
    raw_result = result.get("authoritative_date")
    attempt_date = _valid_date(raw_attempt)
    result_date = _valid_date(raw_result)
    if raw_attempt is not None and attempt_date is None:
        return None, "authoritative_date_invalid"
    if raw_result is not None and result_date is None:
        return None, "authoritative_date_invalid"
    if attempt_date is not None and result_date is not None and attempt_date != result_date:
        return None, "authoritative_date_mismatch"
    resolved = attempt_date or result_date
    if resolved is None:
        return None, "authoritative_date_missing"
    return resolved, None


def _hashes_match(
    state_root: Path,
    attempt: Mapping[str, Any],
    *,
    expected_date: str | None = None,
) -> bool:
    result = attempt.get("result")
    if not isinstance(result, dict):
        return False
    authoritative, date_err = _resolve_authoritative_date(attempt, result)
    if date_err is not None or authoritative is None:
        return False
    if expected_date is not None and authoritative != expected_date:
        return False
    recorded = result.get("hashes")
    if not isinstance(recorded, dict) or not isinstance(recorded.get("input_sha256"), str):
        return False
    directory = _batch_dir(state_root, str(attempt["period"]), authoritative)
    emails_path = directory / "emails.json"
    tmtb_path = directory / "tmtb.json"
    if not emails_path.is_file() or emails_path.is_symlink() or not tmtb_path.is_file() or tmtb_path.is_symlink():
        return False
    try:
        emails_bytes = _read_regular_bytes(emails_path, MAX_JSON_BYTES)
        tmtb_bytes = _read_regular_bytes(tmtb_path, MAX_JSON_BYTES)
    except _OutputRejected:
        return False
    parts = [("emails", emails_bytes), ("tmtb", tmtb_bytes)]
    digest_path = directory / "digest_source.json"
    if recorded.get("digest_source_sha256"):
        if not digest_path.is_file() or digest_path.is_symlink():
            return False
        try:
            digest_bytes = _read_regular_bytes(digest_path, MAX_JSON_BYTES)
        except _OutputRejected:
            return False
        if _sha256_bytes(digest_bytes) != recorded.get("digest_source_sha256"):
            return False
        parts.append(("digest_source", digest_bytes))
    tmtb_source_path = directory / "tmtb_source.json"
    if recorded.get("tmtb_source_sha256"):
        if not tmtb_source_path.is_file() or tmtb_source_path.is_symlink():
            return False
        try:
            source_bytes = _read_regular_bytes(tmtb_source_path, MAX_JSON_BYTES)
        except _OutputRejected:
            return False
        if _sha256_bytes(source_bytes) != recorded.get("tmtb_source_sha256"):
            return False
        parts.append(("tmtb_source", source_bytes))
    if _sha256_bytes(emails_bytes) != recorded.get("emails_sha256"):
        return False
    if _sha256_bytes(tmtb_bytes) != recorded.get("tmtb_sha256"):
        return False
    return _combined_hash(parts) == recorded.get("input_sha256")


def _finish_tmtb(
    config: PrepareConfig,
    state_root: Path,
    attempt: dict[str, Any],
    runner: JsonCommandRunner,
    env_builder: NonarchiveEnvBuilder,
    *,
    allow_call: bool,
) -> dict[str, Any]:
    if attempt["tmtb"].get("still_running"):
        _clear_dead_pid(attempt["tmtb"])
        if attempt["tmtb"].get("still_running"):
            _set_result(
                attempt,
                ok=False,
                usable=False,
                preparation_status="unresolved",
                reason="tmtb_child_may_still_be_running",
                authoritative_date=attempt.get("authoritative_date"),
                digest_outcome=attempt["digest"].get("outcome"),
                emails_count=(attempt.get("mail") or {}).get("emails_count"),
                priority_senders=(attempt.get("mail") or {}).get("priority_senders"),
                funda=(attempt.get("mail") or {}).get("funda"),
                image_backlog=(attempt.get("mail") or {}).get("image_backlog"),
            )
            _persist(state_root, attempt)
            return _public_from_attempt(attempt, digest_invoked=False, tmtb_invoked=False, reused=False)
    invoked = False
    child: ChildResult | None = None
    if not attempt["tmtb"].get("claimed") and allow_call:
        child_env = _child_env(config, env_builder)
        attempt["tmtb"]["claimed"] = True
        attempt["tmtb_claimed_unix"] = time.time()
        attempt["phase"] = "tmtb_claimed"
        _persist(state_root, attempt)
        try:
            child = _invoke(
                config,
                runner,
                _tmtb_argv(config, str(attempt["authoritative_date"]), str(attempt["period"])),
                child_env,
                lambda pid: _note_tmtb_spawn(state_root, attempt, pid),
            )
        except Exception:
            attempt["tmtb"]["outcome"] = "runner_exception"
            _clear_dead_pid(attempt["tmtb"])
            if attempt["tmtb"].get("still_running"):
                _set_result(
                    attempt,
                    ok=False,
                    usable=False,
                    preparation_status="unresolved",
                    reason="tmtb_child_may_still_be_running",
                    authoritative_date=attempt.get("authoritative_date"),
                    digest_outcome=attempt["digest"].get("outcome"),
                    emails_count=(attempt.get("mail") or {}).get("emails_count"),
                    priority_senders=(attempt.get("mail") or {}).get("priority_senders"),
                    funda=(attempt.get("mail") or {}).get("funda"),
                    image_backlog=(attempt.get("mail") or {}).get("image_backlog"),
                )
                _persist(state_root, attempt)
                return _public_from_attempt(
                    attempt,
                    digest_invoked=False,
                    tmtb_invoked=True,
                    reused=False,
                )
            child = None
            attempt["tmtb"]["claimed"] = True
        invoked = True
    if _capture_tmtb(config, state_root, attempt, child) != "ready":
        return _public_from_attempt(attempt, digest_invoked=False, tmtb_invoked=invoked, reused=False)
    _write_snapshots(state_root, attempt)
    _persist(state_root, attempt)
    _drop_runtime(attempt)
    return _public_from_attempt(attempt, digest_invoked=False, tmtb_invoked=invoked, reused=False)


def _drop_runtime(attempt: dict[str, Any]) -> None:
    for key in _RUNTIME_KEYS:
        attempt.pop(key, None)


def _mail_terminal(attempt: Mapping[str, Any]) -> bool:
    if attempt.get("digest", {}).get("outcome") not in _TERMINAL_DIGEST_OUTCOMES:
        return False
    if not isinstance(attempt.get("mail"), dict):
        return False
    return _valid_date(attempt.get("authoritative_date")) is not None


def _digest_failure_reason(error: str | None, outcome: object) -> str:
    if error == "too_large":
        return "digest_output_too_large"
    if error == "ambiguous":
        return "digest_ambiguous_output"
    if error == "uncommitted_mail_batch":
        return "uncommitted_mail_batch"
    if error == "invalid":
        return "digest_invalid_output"
    if outcome == "timeout":
        return "digest_timeout_no_output"
    return "digest_no_output"


def _recover_digest_file(
    config: PrepareConfig,
    state_root: Path,
    attempt: dict[str, Any],
    *,
    allow_feishu_recovery: bool = True,
) -> bool:
    """Adopt one fresh expected digest file. Never invokes the digest command."""

    doc, raw, kind, error = _select_digest(
        config, attempt, None, allow_feishu_recovery=allow_feishu_recovery
    )
    if kind == "file" and doc is not None:
        emails = list(doc["emails"])
        _accept_mail_metadata(
            attempt,
            outcome="recovered",
            authoritative_date=str(doc["date"]),
            emails=emails,
            funda_ingestion=doc.get("funda_ingestion"),
            image_ingestion=doc.get("image_ingestion"),
        )
        attempt["_digest_doc"] = doc
        attempt["_digest_raw"] = raw
        _persist(state_root, attempt)
        return True
    if attempt["digest"].get("outcome") == "revoked" and error == "missing":
        _mark_unresolved(attempt, "integration_epoch_revoked", outcome="revoked")
        _persist(state_root, attempt)
        return False
    reason = _digest_failure_reason(error, attempt["digest"].get("outcome"))
    outcome = {
        "digest_output_too_large": "too_large",
        "digest_ambiguous_output": "ambiguous",
        "digest_invalid_output": "invalid_output",
        "digest_timeout_no_output": "timeout",
    }.get(reason, "no_output")
    _mark_unresolved(attempt, reason, outcome=outcome)
    _persist(state_root, attempt)
    return False


def _load_terminal_emails(config: PrepareConfig, state_root: Path, attempt: dict[str, Any]) -> bool:
    if attempt["digest"].get("outcome") == DIGEST_EMPTY_STATUS:
        attempt["_digest_doc"] = None
        attempt["_digest_raw"] = None
        return True
    if isinstance(attempt.get("_digest_doc"), dict):
        return True
    saved = _load_saved_emails(state_root, attempt)
    if saved is not None:
        attempt["_digest_doc"] = {
            "emails": saved,
            "date": attempt.get("authoritative_date"),
            "period": attempt["period"],
        }
        attempt["_digest_raw"] = None
        return True
    doc, raw, _path, error = _load_digest_file(
        config,
        str(attempt["authoritative_date"]),
        str(attempt["period"]),
    )
    if error is None and doc is not None:
        attempt["_digest_doc"] = doc
        attempt["_digest_raw"] = raw
        return True
    _mark_unresolved(attempt, "digest_no_output", outcome="no_output")
    _persist(state_root, attempt)
    return False


def _load_saved_emails(state_root: Path, attempt: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    authoritative = attempt.get("authoritative_date")
    if not isinstance(authoritative, str):
        return None
    path = _batch_dir(state_root, str(attempt["period"]), authoritative) / "emails.json"
    if not path.is_file() or path.is_symlink():
        return None
    try:
        raw = _read_regular_bytes(path, MAX_JSON_BYTES)
        value = json.loads(raw.decode("utf-8"))
    except (_OutputRejected, UnicodeError, json.JSONDecodeError):
        return None
    if isinstance(value, list) and all(isinstance(item, dict) for item in value):
        return value
    return None


def _resume(
    config: PrepareConfig,
    state_root: Path,
    attempt: dict[str, Any],
    runner: JsonCommandRunner,
    env_builder: NonarchiveEnvBuilder,
    *,
    mail_bundle: Mapping[str, Any] | None = None,
    backend_base_url: str = "",
    admin_token: str = "",
    automation_execution_id: str | None = None,
    allow_feishu_recovery: bool = False,
) -> dict[str, Any]:
    """Continue one claimed batch.

    For legacy Gmail attempts this never restarts the digest child. For Feishu
    mail-staged attempts where the prior child exited before writing an
    epoch-committed batch snapshot, recovery re-invokes the child under the
    original bound epoch so Step 0 completes staged artifacts rather than
    delivering a half-committed batch.
    """

    _attach_state(attempt, state_root)
    if attempt.get("phase") == "complete":
        if _hashes_match(state_root, attempt):
            return _public_from_attempt(attempt, digest_invoked=False, tmtb_invoked=False, reused=True)
        _set_result(
            attempt,
            ok=False,
            usable=False,
            preparation_status="snapshot_hash_mismatch",
            reason="snapshot_hash_mismatch",
            hashes=None,
        )
        return _public_from_attempt(attempt, digest_invoked=False, tmtb_invoked=False, reused=False)
    caller_is_feishu = allow_feishu_recovery or _caller_uses_feishu_production(mail_bundle)
    if _is_incompatible_incomplete_feishu_attempt(
        attempt, caller_is_feishu_prod=caller_is_feishu
    ):
        # Refuse to process or mutate an incomplete Feishu attempt in Gmail mode.
        public = _public_from_attempt(attempt, digest_invoked=False, tmtb_invoked=False, reused=False)
        public["ok"] = False
        public["usable"] = False
        public["preparation_status"] = "unresolved"
        public["reason"] = (
            "digest_child_may_still_be_running"
            if _feishu_attempt_has_live_digest(attempt)
            else "incompatible_incomplete_feishu_attempt"
        )
        return public
    digest = attempt.get("digest")
    if not isinstance(digest, dict):
        _mark_unresolved(attempt, "digest_no_output", outcome="no_output")
        _persist(state_root, attempt)
        return _public_from_attempt(attempt, digest_invoked=False, tmtb_invoked=False, reused=False)
    if digest.get("still_running"):
        _clear_dead_pid(digest)
        if digest.get("still_running"):
            _mark_unresolved(attempt, "digest_child_may_still_be_running", outcome="still_running")
            _persist(state_root, attempt)
            return _public_from_attempt(attempt, digest_invoked=False, tmtb_invoked=False, reused=False)
    digest_invoked = False
    if not _mail_terminal(attempt):
        eff_feishu_recovery = allow_feishu_recovery or (
            mail_bundle is not None
            and _mail_production_source(mail_bundle) in _FEISHU_PRODUCTION_SOURCES
        )
        if not _recover_digest_file(
            config, state_root, attempt, allow_feishu_recovery=eff_feishu_recovery
        ):
            can_resume_feishu = (
                eff_feishu_recovery
                and _attempt_uses_feishu_production(attempt)
                and mail_bundle is not None
                and _mail_production_source(mail_bundle) in _FEISHU_PRODUCTION_SOURCES
            )
            if not can_resume_feishu:
                return _public_from_attempt(attempt, digest_invoked=False, tmtb_invoked=False, reused=False)
            assert mail_bundle is not None
            digest_invoked = True
            child_env = _child_env(config, env_builder)
            attempt["mail_bundle"] = mail_bundle
            mail_proxy: Any = None
            stdin_bytes: bytes | None = None
            exec_ident = str(automation_execution_id or attempt.get("execution_id") or "").strip()
            try:
                mail_proxy, stdin_bytes = _start_mail_uds_proxy(
                    mail_bundle,
                    execution_id=exec_ident,
                    backend_base_url=backend_base_url,
                    admin_token=admin_token,
                )
                attempt["_mail_proxy"] = mail_proxy
                child = _invoke(
                    config,
                    runner,
                    _digest_argv(config, str(attempt["period"]), use_mail_proxy_stdin=True),
                    child_env,
                    lambda pid: _note_digest_spawn(state_root, attempt, pid),
                    input_bytes=stdin_bytes,
                )
            except Exception:
                _clear_dead_pid(attempt["digest"])
                if attempt["digest"].get("still_running"):
                    _mark_unresolved(attempt, "digest_child_may_still_be_running", outcome="still_running")
                else:
                    _mark_unresolved(attempt, "digest_runner_exception", outcome="runner_exception")
                _persist(state_root, attempt)
                return _public_from_attempt(attempt, digest_invoked=True, tmtb_invoked=False, reused=False)
            finally:
                proxy_revoked = bool(getattr(mail_proxy, "is_revoked", False)) if mail_proxy is not None else False
                if mail_proxy is not None:
                    try:
                        mail_proxy.stop()
                    except Exception:
                        pass
                attempt.pop("mail_bundle", None)
                attempt.pop("_mail_proxy", None)
            if proxy_revoked:
                logger.error(
                    "ALARM: Market-digest resume fetch stopped due to revoked/invalid Feishu authorization (period=%s)",
                    attempt.get("period"),
                )
                _mark_unresolved(attempt, "integration_epoch_revoked", outcome="revoked")
                _persist(state_root, attempt)
                return _public_from_attempt(attempt, digest_invoked=True, tmtb_invoked=False, reused=False)
            parsed_stdout = _parse_json_object(child.stdout)
            if isinstance(parsed_stdout, dict) and parsed_stdout.get("code") == "integration_epoch_revoked":
                logger.error(
                    "ALARM: Market-digest resume child stopped due to revoked/invalid Feishu authorization (period=%s)",
                    attempt.get("period"),
                )
                _mark_unresolved(attempt, "integration_epoch_revoked", outcome="revoked")
                _persist(state_root, attempt)
                return _public_from_attempt(attempt, digest_invoked=True, tmtb_invoked=False, reused=False)
            if _capture_digest(config, state_root, attempt, child) != "ready":
                return _public_from_attempt(attempt, digest_invoked=True, tmtb_invoked=False, reused=False)
    elif not _load_terminal_emails(config, state_root, attempt):
        return _public_from_attempt(attempt, digest_invoked=False, tmtb_invoked=False, reused=False)
    tmtb = attempt.get("tmtb")
    claimed = isinstance(tmtb, dict) and bool(tmtb.get("claimed"))
    finished = _finish_tmtb(
        config,
        state_root,
        attempt,
        runner,
        env_builder,
        allow_call=not claimed,
    )
    if digest_invoked:
        finished["digest_invoked"] = True
    return finished


def _start_mail_uds_proxy(
    mail_bundle: Mapping[str, Any],
    *,
    execution_id: str = "",
    backend_base_url: str = "",
    admin_token: str = "",
) -> tuple[Any, bytes]:
    try:
        from scripts.dalton.feishu_mail_uds_proxy import FeishuMailReadOnlyUdsProxy
    except ImportError:
        from feishu_mail_uds_proxy import FeishuMailReadOnlyUdsProxy

    proxy = FeishuMailReadOnlyUdsProxy(
        mail_bundle,
        execution_id=execution_id,
        backend_base_url=backend_base_url,
        admin_token=admin_token,
    )
    descriptor = proxy.start()
    stdin_bytes = (json.dumps(descriptor, ensure_ascii=False) + "\n").encode("utf-8")
    return proxy, stdin_bytes


_GMAIL_PROD_SHADOW_BACKENDS = frozenset({"shadow_compare", "shadow_compare_user_only"})


def _sanitize_mail_fetch(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    if "more_unfetched" not in raw or not isinstance(raw.get("more_unfetched"), bool):
        return None
    if "failed_reads" not in raw:
        return None
    raw_failed = raw.get("failed_reads")
    if isinstance(raw_failed, bool) or not isinstance(raw_failed, int) or raw_failed < 0:
        return None

    def _nn_int(value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return 0
        return value

    return {
        "pages": _nn_int(raw.get("pages")),
        "listed": _nn_int(raw.get("listed")),
        "more_unfetched": bool(raw.get("more_unfetched")),
        "failed_reads": raw_failed,
    }


def _is_gmail_prod_shadow_bundle(mail_bundle: Mapping[str, Any] | None) -> bool:
    if not isinstance(mail_bundle, Mapping):
        return False
    return (
        (
            _mail_production_source(mail_bundle) == "legacy_gws"
            and bool(str(mail_bundle.get("shadow_source") or "").strip())
        )
        or str(mail_bundle.get("ingest_backend") or "").strip() in _GMAIL_PROD_SHADOW_BACKENDS
    )


def _shadow_failed_stdin_bytes(
    ingest_backend: str,
    reason: str,
    *,
    execution_id: str = "",
) -> bytes:
    backend = str(ingest_backend or "shadow_compare").strip()
    shadow_source = "user_only" if backend == "shadow_compare_user_only" else "dual_feishu"
    desc = {
        "shadow_failed": True,
        "ingest_backend": backend,
        "production_source": "legacy_gws",
        "shadow_source": shadow_source,
        "shadow_error": str(reason or "shadow_failed").strip()[:200],
        "execution_id": str(execution_id or "").strip(),
    }
    return (json.dumps(desc, ensure_ascii=False) + "\n").encode("utf-8")


def _research_data_root_for_config(config: PrepareConfig) -> Path | None:
    env_home = str(os.environ.get("DALTON_RESEARCH_HOME") or "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    out_dir = config.digest_output_dir
    if out_dir is None:
        return None
    if (
        out_dir.name == "output"
        and out_dir.parent.name == "market-digest"
        and out_dir.parent.parent.name == "skills"
    ):
        return out_dir.parents[2]
    return out_dir.parent


def _ensure_failed_shadow_report_on_disk(
    config: PrepareConfig,
    *,
    date_str: str,
    period: str,
    ingest_backend: str,
    reason: str,
    execution_id: str,
    overwrite: bool = False,
    shadow_coverage: Mapping[str, Any] | None = None,
    pre_spawn_report_sha: str | None = None,
) -> tuple[bool, str | None]:
    """Fallback/retry writer ensuring a failed shadow report exists on disk.

    Preserves real partial scan progress if provided via ``shadow_coverage`` or if this
    child execution already wrote a fresh report on disk (distinct from ``pre_spawn_report_sha``).
    Returns ``(written_ok, write_error)``. Never raises so Gmail production is unaffected.
    """
    try:
        data_root = _research_data_root_for_config(config)
        if data_root is None:
            return False, "shadow_report_write_failed:NoDataRoot"
        rep_dir = data_root / "state" / "mail-ingest" / "shadow_reports"
        safe_eid = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(execution_id or "").strip())[:64]
        expected = (
            rep_dir / f"shadow_{date_str}_{period}_{safe_eid}.json"
            if safe_eid
            else rep_dir / f"shadow_{date_str}_{period}.json"
        )
        if not overwrite and expected.is_file():
            return True, None
        eff_shadow_cov: Mapping[str, Any] | None = (
            dict(shadow_coverage) if isinstance(shadow_coverage, Mapping) else None
        )
        if eff_shadow_cov is None and expected.is_file() and not expected.is_symlink():
            try:
                raw_bytes = expected.read_bytes()
                cur_sha = hashlib.sha256(raw_bytes).hexdigest()
                if cur_sha != pre_spawn_report_sha:
                    existing_doc = json.loads(raw_bytes.decode("utf-8"))
                    if (
                        isinstance(existing_doc, Mapping)
                        and str(existing_doc.get("date") or "") == str(date_str)
                        and str(existing_doc.get("period") or "") == str(period)
                        and (
                            not execution_id
                            or str(existing_doc.get("execution_id") or "") == str(execution_id)
                        )
                        and isinstance(existing_doc.get("shadow_coverage"), Mapping)
                    ):
                        eff_shadow_cov = dict(existing_doc["shadow_coverage"])
            except Exception:
                pass
        script_dir = str((config.repo_root / "scripts" / "dalton" / "research_runtime" / "scripts").resolve())
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
        import feishu_mail_ingest as fmi  # type: ignore[import-not-found]

        report = fmi.build_failed_shadow_compare_report(
            date_str=date_str,
            period=period,
            ingest_backend=ingest_backend,
            reason=reason,
            shadow_coverage=eff_shadow_cov,
            execution_id=execution_id,
            shift_succeeded=True,
        )
        fmi.write_shadow_compare_report(data_root, report, shift_succeeded=True)
        return True, None
    except Exception as exc:
        err_code = f"shadow_report_write_failed:{type(exc).__name__}"
        logger.warning(
            "Failed to persist fallback shadow failure report (period=%s, backend=%s, err=%s)",
            period,
            ingest_backend,
            err_code,
        )
        return False, err_code


def _read_shadow_report_sha256(
    config: PrepareConfig, *, date_str: str, period: str, execution_id: str
) -> str | None:
    data_root = _research_data_root_for_config(config)
    if data_root is None:
        return None
    safe_eid = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(execution_id or "").strip())[:64]
    name = f"shadow_{date_str}_{period}_{safe_eid}.json" if safe_eid else f"shadow_{date_str}_{period}.json"
    path = data_root / "state" / "mail-ingest" / "shadow_reports" / name
    if not path.is_file() or path.is_symlink():
        return None
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _record_shadow_execution_verdict(
    config: PrepareConfig, *, execution_id: str, verdict: str, **kwargs: Any
) -> bool:
    """Persist the single authoritative shadow verdict in ``data_root``."""
    eid = str(execution_id or "").strip()
    fmi = _load_feishu_ingest_module(config) if eid else None
    data_root = _research_data_root_for_config(config) if fmi is not None else None
    if fmi is None or data_root is None:
        return False
    try:
        fmi.write_shadow_execution_verdict(
            data_root, execution_id=eid, verdict=verdict, **kwargs
        )
        return True
    except Exception as exc:
        logger.warning(
            "Failed to persist shadow verdict (dir=%s, err=%s)",
            fmi.shadow_verdicts_dir(data_root),
            type(exc).__name__,
        )
        return False


def _record_shadow_shift_outcome(
    config: PrepareConfig,
    state_root: Path,
    attempt: dict[str, Any] | None,
    *,
    period: str,
    exec_ident: str,
    mail_bundle: Mapping[str, Any] | None,
    eff_shadow_failure: Mapping[str, str] | None,
    parsed_stdout: Mapping[str, Any] | None,
    child_timed_out: bool,
    date_str: str | None = None,
    persist_attempt: bool = True,
    pre_spawn_report_sha: str | None = None,
) -> dict[str, Any]:
    """Persist the shadow compare outcome & failure reason.

    Always writes the outcome atomically to ``shadow_state/{period}/{date}.json``
    and the per-execution verdict ledger (``shadow_verdicts/verdict_{exec_id}.json``).
    Reconciliation result drives ``failed`` and writes the first failure reason into
    ``reason`` while preserving all ``all_green_reasons``.
    """
    eff_date = str(
        date_str
        or (attempt.get("authoritative_date") if isinstance(attempt, Mapping) else "")
        or (attempt.get("started_hkt_date") if isinstance(attempt, Mapping) else "")
        or hong_kong_date(datetime.now(HKT))
    )
    child_shadow = (
        parsed_stdout.get("shadow_compare")
        if isinstance(parsed_stdout, Mapping) and isinstance(parsed_stdout.get("shadow_compare"), Mapping)
        else None
    )
    shadow_backend = str(
        (eff_shadow_failure.get("ingest_backend") if isinstance(eff_shadow_failure, Mapping) else "")
        or ((mail_bundle or {}).get("ingest_backend") if isinstance(mail_bundle, Mapping) else "")
        or "shadow_compare"
    ).strip() or "shadow_compare"

    reasons: list[str] = []
    if child_shadow is not None:
        raw_reasons = child_shadow.get("all_green_reasons")
        if isinstance(raw_reasons, list):
            for r in raw_reasons:
                s = str(r or "").strip()[:200]
                if s and s not in reasons:
                    reasons.append(s)

    host_reason = (
        str(eff_shadow_failure.get("reason") or "").strip()[:200]
        if isinstance(eff_shadow_failure, Mapping)
        else ""
    )
    if child_timed_out and not host_reason:
        host_reason = "shadow_scan_timeout"
    child_error = (
        str(child_shadow.get("shadow_error") or "").strip()[:200]
        if child_shadow is not None
        else ""
    )
    report_write_error = (
        str(child_shadow.get("report_write_error") or "").strip()[:200] or None
        if child_shadow is not None
        else None
    )

    failed_reads = 0
    prod_failed_reads = 0
    if child_shadow is not None:
        try:
            failed_reads = max(0, int(child_shadow.get("failed_reads") or 0))
        except (TypeError, ValueError):
            failed_reads = 1
        try:
            prod_failed_reads = max(0, int(child_shadow.get("prod_failed_reads") or 0))
        except (TypeError, ValueError):
            prod_failed_reads = 1
        report_written = bool(child_shadow.get("report_written", True))
        if failed_reads > 0 and prod_failed_reads > 0 and not child_error:
            child_error = "shadow_and_prod_read_failed"
        elif failed_reads > 0 and not child_error:
            child_error = "shadow_read_failed"
        elif prod_failed_reads > 0 and not child_error:
            child_error = "prod_read_failed"
        if failed_reads > 0 and "shadow_read_failed" not in reasons:
            reasons.append("shadow_read_failed")
        if prod_failed_reads > 0 and "prod_read_failed" not in reasons:
            reasons.append("prod_read_failed")
    else:
        report_written = False
        if not host_reason:
            host_reason = "shadow_scan_timeout" if child_timed_out else "shadow_result_missing"

    if host_reason and host_reason not in reasons:
        reasons.insert(0, host_reason)
    if child_error and child_error not in reasons:
        reasons.append(child_error)
    if report_write_error and report_write_error not in reasons:
        reasons.append(report_write_error)

    all_green = bool(
        child_shadow is not None
        and child_shadow.get("all_green")
        and child_shadow.get("ok")
        and report_written
        and failed_reads == 0
        and prod_failed_reads == 0
        and not reasons
    )
    shadow_ok = all_green
    failed = not all_green
    primary_reason: str | None = (
        host_reason
        or child_error
        or report_write_error
        or (reasons[0] if reasons else None)
        or ("shadow_compare_failed" if failed else None)
    )
    if primary_reason and primary_reason not in reasons:
        reasons.insert(0, primary_reason)

    force_overwrite = bool(host_reason or child_timed_out or not report_written)

    if failed and (not report_written or force_overwrite):
        retry_reason = primary_reason or "shadow_failed"
        child_shadow_cov = (
            child_shadow.get("shadow_coverage")
            if isinstance(child_shadow, Mapping)
            and isinstance(child_shadow.get("shadow_coverage"), Mapping)
            else None
        )
        retry_ok, retry_err = _ensure_failed_shadow_report_on_disk(
            config,
            date_str=eff_date,
            period=period,
            ingest_backend=shadow_backend,
            reason=retry_reason,
            execution_id=exec_ident,
            overwrite=force_overwrite,
            shadow_coverage=child_shadow_cov,
            pre_spawn_report_sha=pre_spawn_report_sha,
        )
        if retry_ok:
            report_written = True
            report_write_error = None
        else:
            report_written = False
            report_write_error = retry_err or report_write_error or "shadow_report_write_failed"
            if report_write_error not in reasons:
                reasons.append(report_write_error)
            if primary_reason is None:
                primary_reason = report_write_error
            shadow_ok = False
            all_green = False
            failed = True

    report_sha = (
        _read_shadow_report_sha256(
            config, date_str=eff_date, period=period, execution_id=exec_ident
        )
        if report_written
        else None
    )
    if all_green and not report_sha:
        # Cannot confirm persisted report file on disk -> fail closed
        all_green = False
        shadow_ok = False
        failed = True
        unconf_reason = "shadow_report_unconfirmed"
        if primary_reason is None:
            primary_reason = unconf_reason
        if unconf_reason not in reasons:
            reasons.insert(0, unconf_reason)

    if all_green and report_written:
        verdict_status = "green"
    elif not report_written:
        verdict_status = "write_failed"
    elif primary_reason == "shadow_report_unconfirmed":
        verdict_status = "unconfirmed"
    else:
        verdict_status = "failed"

    verdict_ok = _record_shadow_execution_verdict(
        config,
        execution_id=exec_ident,
        verdict=verdict_status,
        ok=shadow_ok,
        all_green=all_green,
        report_written=report_written,
        reason=primary_reason,
        all_green_reasons=reasons,
        period=period,
        date_str=eff_date,
        ingest_backend=shadow_backend,
        report_sha256=report_sha or "",
    )
    if exec_ident and all_green and not verdict_ok:
        all_green = False
        shadow_ok = False
        failed = True
        vw_reason = "shadow_verdict_write_failed"
        primary_reason = vw_reason
        if vw_reason not in reasons:
            reasons.insert(0, vw_reason)

    shadow_state: dict[str, Any] = {
        "ingest_backend": shadow_backend,
        "ok": shadow_ok,
        "all_green": all_green,
        "failed": failed,
        "reason": primary_reason,
        "all_green_reasons": reasons,
        "failed_reads": failed_reads,
        "prod_failed_reads": prod_failed_reads,
        "report_written": report_written,
        "report_write_error": report_write_error,
        "execution_id": exec_ident,
    }
    try:
        _save_shadow_state(state_root, period, eff_date, shadow_state)
    except OSError as exc:
        logger.warning(
            "Failed to persist isolated shadow_state file (period=%s, date=%s, err=%s)",
            period,
            eff_date,
            type(exc).__name__,
        )
    if persist_attempt and isinstance(attempt, dict):
        attempt["shadow_compare"] = dict(shadow_state)
        _persist(state_root, attempt)
    return shadow_state


def _run_isolated_shadow_subprocess(
    config: PrepareConfig,
    state_root: Path,
    attempt: dict[str, Any] | None,
    *,
    period: str,
    date_str: str,
    exec_ident: str,
    runner: JsonCommandRunner,
    env_builder: NonarchiveEnvBuilder,
    mail_bundle: Mapping[str, Any] | None = None,
    backend_base_url: str = "",
    admin_token: str = "",
    shadow_failure: Mapping[str, Any] | None = None,
    formal_digest_path: Path | None = None,
    formal_empty_shift: bool = False,
    formal_coverage: Mapping[str, Any] | None = None,
    persist_attempt: bool = False,
) -> dict[str, Any]:
    """Run Feishu shadow scan + epoch check + report write in its OWN isolated subprocess.

    Invoked strictly AFTER formal Gmail digest & TMTB have completed and persisted.
    Reads formal output strictly read-only (never deletes or modifies formal files),
    uses its own independent deadline (`_shadow_subprocess_timeout_seconds()`), and
    records outcome only to ``shadow_state`` and ``shadow_reports``.
    """
    eff_shadow_failure: dict[str, str] | None = (
        {
            "ingest_backend": str(shadow_failure.get("ingest_backend") or "shadow_compare").strip(),
            "reason": str(shadow_failure.get("reason") or "shadow_failed").strip(),
        }
        if isinstance(shadow_failure, Mapping)
        else None
    )
    shadow_backend = str(
        (eff_shadow_failure.get("ingest_backend") if eff_shadow_failure else "")
        or ((mail_bundle or {}).get("ingest_backend") if isinstance(mail_bundle, Mapping) else "")
        or "shadow_compare"
    ).strip() or "shadow_compare"

    mail_proxy: Any = None
    stdin_bytes: bytes | None = None
    parsed_stdout: Mapping[str, Any] | None = None
    child_timed_out = False
    proxy_revoked = False
    child_env = _child_env(config, env_builder)
    pre_spawn_report_sha = _read_shadow_report_sha256(
        config, date_str=date_str, period=period, execution_id=exec_ident
    )

    try:
        if eff_shadow_failure is not None:
            stdin_bytes = _shadow_failed_stdin_bytes(
                eff_shadow_failure["ingest_backend"],
                eff_shadow_failure["reason"],
                execution_id=exec_ident,
            )
        elif mail_bundle is not None:
            try:
                mail_proxy, stdin_bytes = _start_mail_uds_proxy(
                    mail_bundle,
                    execution_id=exec_ident,
                    backend_base_url=backend_base_url,
                    admin_token=admin_token,
                )
            except Exception as exc:
                fail_reason = f"shadow_proxy_start_failed:{type(exc).__name__}"
                logger.warning(
                    "Shadow UDS proxy failed to start; recording failed shadow compare (backend=%s, reason=%s)",
                    shadow_backend,
                    fail_reason,
                )
                eff_shadow_failure = {
                    "ingest_backend": shadow_backend,
                    "reason": fail_reason,
                }
                stdin_bytes = _shadow_failed_stdin_bytes(
                    shadow_backend,
                    fail_reason,
                    execution_id=exec_ident,
                )
        else:
            eff_shadow_failure = {
                "ingest_backend": shadow_backend,
                "reason": "shadow_bundle_missing",
            }
            stdin_bytes = _shadow_failed_stdin_bytes(
                shadow_backend,
                "shadow_bundle_missing",
                execution_id=exec_ident,
            )

        scan_timeout_s = _resolve_shadow_scan_timeout_seconds(config)
        child = _invoke(
            config,
            runner,
            _shadow_compare_argv(
                config,
                period,
                date_str,
                formal_digest_path=formal_digest_path,
                formal_empty_shift=formal_empty_shift,
                formal_coverage=formal_coverage,
                shadow_timeout_seconds=scan_timeout_s,
            ),
            child_env,
            lambda _pid: None,
            input_bytes=stdin_bytes,
            timeout_seconds=_shadow_subprocess_timeout_seconds(
                config, scan_timeout_seconds=scan_timeout_s
            ),
        )
        child_timed_out = bool(child.timed_out)
        parsed_stdout = _parse_json_object(child.stdout)
    except Exception as exc:
        logger.warning(
            "Isolated shadow subprocess failed (period=%s, backend=%s, err=%s)",
            period,
            shadow_backend,
            type(exc).__name__,
        )
        if eff_shadow_failure is None:
            eff_shadow_failure = {
                "ingest_backend": shadow_backend,
                "reason": f"shadow_runner_exception:{type(exc).__name__}",
            }
    finally:
        proxy_revoked = bool(getattr(mail_proxy, "is_revoked", False)) if mail_proxy is not None else False
        if mail_proxy is not None:
            try:
                mail_proxy.stop()
            except Exception:
                pass

    if proxy_revoked and eff_shadow_failure is None:
        logger.warning(
            "Shadow Feishu authorization revoked during isolated shadow shift (period=%s)",
            period,
        )
        eff_shadow_failure = {
            "ingest_backend": shadow_backend,
            "reason": "integration_epoch_revoked",
        }

    return _record_shadow_shift_outcome(
        config,
        state_root,
        attempt,
        period=period,
        exec_ident=exec_ident,
        mail_bundle=mail_bundle,
        eff_shadow_failure=eff_shadow_failure,
        parsed_stdout=parsed_stdout,
        child_timed_out=child_timed_out,
        date_str=date_str,
        persist_attempt=persist_attempt,
        pre_spawn_report_sha=pre_spawn_report_sha,
    )


def _begin(
    config: PrepareConfig,
    state_root: Path,
    period: str,
    now: datetime,
    runner: JsonCommandRunner,
    env_builder: NonarchiveEnvBuilder,
    *,
    on_persisted: Callable[[dict[str, Any]], None] | None = None,
    mail_bundle: Mapping[str, Any] | None = None,
    backend_base_url: str = "",
    admin_token: str = "",
    automation_execution_id: str | None = None,
) -> dict[str, Any]:
    child_env = _child_env(config, env_builder)
    attempt = _new_attempt(
        config,
        period,
        hong_kong_date(now),
        now,
    )
    _attach_state(attempt, state_root)
    is_feishu_prod = (
        mail_bundle is not None
        and _mail_production_source(mail_bundle) in _FEISHU_PRODUCTION_SOURCES
    )
    if is_feishu_prod and mail_bundle is not None:
        attempt["mail_production_source"] = _mail_production_source(mail_bundle)
        attempt["mail_bundle"] = mail_bundle
    _persist(state_root, attempt)
    if on_persisted is not None:
        on_persisted(attempt)

    mail_proxy: Any = None
    stdin_bytes: bytes | None = None
    exec_ident = str(automation_execution_id or attempt.get("execution_id") or "").strip()
    try:
        # Mode 3 (Feishu production) starts UDS proxy for the digest child.
        # Mode 1 (legacy_gws) and Mode 2 (Gmail formal in shadow mode) NEVER start a Feishu proxy,
        # NEVER pass --mail-proxy-stdin, and NEVER perform any shadow work in the formal subprocess.
        if is_feishu_prod and mail_bundle is not None:
            mail_proxy, stdin_bytes = _start_mail_uds_proxy(
                mail_bundle,
                execution_id=exec_ident,
                backend_base_url=backend_base_url,
                admin_token=admin_token,
            )
            attempt["_mail_proxy"] = mail_proxy
        child = _invoke(
            config,
            runner,
            _digest_argv(
                config,
                period,
                use_mail_proxy_stdin=(stdin_bytes is not None),
            ),
            child_env,
            lambda pid: _note_digest_spawn(state_root, attempt, pid),
            input_bytes=stdin_bytes,
        )
    except Exception:
        _clear_dead_pid(attempt["digest"])
        if attempt["digest"].get("still_running"):
            _mark_unresolved(attempt, "digest_child_may_still_be_running", outcome="still_running")
        else:
            _mark_unresolved(attempt, "digest_runner_exception", outcome="runner_exception")
        _persist(state_root, attempt)
        return _public_from_attempt(attempt, digest_invoked=True, tmtb_invoked=False, reused=False)
    finally:
        proxy_revoked = bool(getattr(mail_proxy, "is_revoked", False)) if mail_proxy is not None else False
        if mail_proxy is not None:
            try:
                mail_proxy.stop()
            except Exception:
                pass
        attempt.pop("mail_bundle", None)
        attempt.pop("_mail_proxy", None)

    if is_feishu_prod and proxy_revoked:
        logger.error(
            "ALARM: Market-digest fetch stopped due to revoked/invalid Feishu authorization (period=%s)",
            period,
        )
        _mark_unresolved(attempt, "integration_epoch_revoked", outcome="revoked")
        _persist(state_root, attempt)
        return _public_from_attempt(attempt, digest_invoked=True, tmtb_invoked=False, reused=False)
    parsed_stdout = _parse_json_object(child.stdout)
    if (
        is_feishu_prod
        and isinstance(parsed_stdout, dict)
        and parsed_stdout.get("code") == "integration_epoch_revoked"
    ):
        logger.error(
            "ALARM: Market-digest child stopped due to revoked/invalid Feishu authorization (period=%s)",
            period,
        )
        _mark_unresolved(attempt, "integration_epoch_revoked", outcome="revoked")
        _persist(state_root, attempt)
        return _public_from_attempt(attempt, digest_invoked=True, tmtb_invoked=False, reused=False)

    capture_status = _capture_digest(config, state_root, attempt, child)
    if capture_status != "ready":
        return _public_from_attempt(attempt, digest_invoked=True, tmtb_invoked=False, reused=False)
    formal_result = _finish_tmtb(
        config,
        state_root,
        attempt,
        runner,
        env_builder,
        allow_call=True,
    )
    formal_result["digest_invoked"] = True
    return formal_result


def prepare_inputs(
    config: PrepareConfig,
    period: str,
    *,
    now: datetime | None = None,
    runner: JsonCommandRunner | None = None,
    env_builder: NonarchiveEnvBuilder | None = None,
) -> dict[str, Any]:
    """Prepare one batch. Concurrent callers serialize on the period lock."""

    checked = validate_config(config)
    selected = _normalize_period(period)
    current = now if now is not None else datetime.now(HKT)
    if current.tzinfo is None:
        raise PrepareConfigError("now must be timezone-aware")
    command_runner = runner or run_json_command
    builder = env_builder or build_nonarchive_subprocess_env
    _mkdir(checked.state_root)
    with _period_lock(checked.state_root, selected):
        blocked = _reconcile_running_digests(checked.state_root, selected)
        if blocked is not None:
            return blocked
        existing = _covering_attempt(checked.state_root, selected, hong_kong_date(current))
        if existing is None or _is_incompatible_incomplete_feishu_attempt(
            existing, caller_is_feishu_prod=False
        ):
            return _begin(checked, checked.state_root, selected, current, command_runner, builder)
        return _resume(checked, checked.state_root, existing, command_runner, builder)


_BINDING_KEYS = frozenset(
    {
        "schema",
        "automation_execution_id",
        "period",
        "prepared_execution_id",
        "started_hkt_date",
        "authoritative_date",
        "batch_id",
        "hashes",
    }
)
_HASH_FIELD_KEYS = (
    "input_sha256",
    "emails_sha256",
    "tmtb_sha256",
    "digest_source_sha256",
    "tmtb_source_sha256",
)
_HEX_CHARS = frozenset("0123456789abcdef")


def _canonical_automation_id(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        parsed = uuid.UUID(value)
    except (TypeError, ValueError, AttributeError):
        return None
    if str(parsed) != value:
        return None
    return value


def _hex32(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 32
        and all(char in _HEX_CHARS for char in value)
    )


def _hex64(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in _HEX_CHARS for char in value)
    )


def _copy_hashes(value: object) -> dict[str, Any] | None:
    if not isinstance(value, Mapping) or set(value) != set(_HASH_FIELD_KEYS):
        return None
    copied: dict[str, Any] = {}
    for key in _HASH_FIELD_KEYS:
        item = value.get(key)
        if key in {"digest_source_sha256", "tmtb_source_sha256"} and item is None:
            copied[key] = None
            continue
        if not _hex64(item):
            return None
        copied[key] = item
    return copied


def _attempt_identity_ok(attempt: Mapping[str, Any], period: str) -> bool:
    schema = attempt.get("schema")
    if schema != SCHEMA or isinstance(schema, bool):
        return False
    if attempt.get("period") != period:
        return False
    if _valid_date(attempt.get("started_hkt_date")) is None:
        return False
    if not _hex32(attempt.get("execution_id")):
        return False
    if not isinstance(attempt.get("digest"), dict):
        return False
    if not isinstance(attempt.get("tmtb"), dict):
        return False
    return True


def _contained(path: Path, parent: Path) -> bool:
    if parent.is_symlink() or path.is_symlink():
        return False
    try:
        path.resolve().relative_to(parent.resolve())
    except (OSError, ValueError):
        return False
    return True


def _read_state_mapping(
    path: Path,
    parent: Path,
    max_bytes: int,
) -> tuple[dict[str, Any] | None, str]:
    """Return ``(document, "ok"|"missing"|"corrupt")`` without following a link."""

    try:
        if not _contained(path, parent):
            return None, "corrupt"
        if not path.exists():
            return None, "missing"
        raw = _read_regular_bytes(path, max_bytes)
    except _OutputRejected:
        return None, "corrupt"
    except OSError:
        return None, "corrupt"
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None, "corrupt"
    if not isinstance(value, dict):
        return None, "corrupt"
    return value, "ok"


def _binding_file(state_root: Path, canonical_id: str) -> Path:
    directory = state_root / "executions"
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise PrepareConfigError("state record must be a regular file")
    path = directory / f"{canonical_id}.json"
    if not _contained(path, directory):
        raise PrepareConfigError("state record must be a regular file")
    return path


@contextmanager
def _execution_lock(state_root: Path, canonical_id: str):
    """Same thread lock plus flock as a period lock, named only by a UUID."""

    if _canonical_automation_id(canonical_id) != canonical_id:
        raise PrepareConfigError("automation_execution_id must be a canonical UUID")
    lock_dir = state_root / "locks"
    if lock_dir.is_symlink():
        raise PrepareConfigError("state record must be a regular file")
    _mkdir(lock_dir)
    lock_path = lock_dir / f"execution_{canonical_id}.lock"
    if lock_path.is_symlink() or not _contained(lock_path, lock_dir):
        raise PrepareConfigError("state record must be a regular file")
    thread_lock = _thread_lock_for(lock_path.resolve())
    with thread_lock:
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(lock_path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _execution_refusal(
    code: str,
    *,
    period: str | None,
    automation_execution_id: str | None,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "ok": False,
        "usable": False,
        "preparation_status": code,
        "reason": code,
        "period": period,
        "started_hkt_date": None,
        "authoritative_date": None,
        "execution_id": None,
        "automation_execution_id": automation_execution_id,
        "digest_outcome": None,
        "digest_invoked": False,
        "tmtb_invoked": False,
        "reused": False,
        "emails_count": None,
        "priority_senders": None,
        "funda": None,
        "image_backlog": None,
        "tmtb": None,
        "hashes": None,
        "batch_id": None,
    }


def _binding_refusal(code: str, automation_execution_id: str | None) -> dict[str, Any]:
    return {
        "ok": False,
        "code": code,
        "automation_execution_id": automation_execution_id,
    }


def _validated_binding(
    document: Mapping[str, Any],
    canonical_id: str,
) -> dict[str, Any] | None:
    if set(document) != _BINDING_KEYS:
        return None
    schema = document.get("schema")
    if schema != SCHEMA or isinstance(schema, bool):
        return None
    if document.get("automation_execution_id") != canonical_id:
        return None
    period = document.get("period")
    if period not in {"AM", "PM"}:
        return None
    if not _hex32(document.get("prepared_execution_id")):
        return None
    started = _valid_date(document.get("started_hkt_date"))
    if started is None:
        return None
    raw_date = document.get("authoritative_date")
    if raw_date is None:
        authoritative = None
    else:
        authoritative = _valid_date(raw_date)
        if authoritative is None:
            return None
    raw_batch = document.get("batch_id")
    if raw_batch is None:
        batch_id = None
    elif (
        authoritative is not None
        and isinstance(raw_batch, str)
        and raw_batch == f"{period}/{authoritative}"
    ):
        batch_id = raw_batch
    else:
        return None
    raw_hashes = document.get("hashes")
    if raw_hashes is None:
        hashes = None
    else:
        hashes = _copy_hashes(raw_hashes)
        if hashes is None:
            return None
    return {
        "schema": SCHEMA,
        "automation_execution_id": canonical_id,
        "period": period,
        "prepared_execution_id": document["prepared_execution_id"],
        "started_hkt_date": started,
        "authoritative_date": authoritative,
        "batch_id": batch_id,
        "hashes": hashes,
    }


def _load_binding(
    state_root: Path,
    canonical_id: str,
) -> tuple[dict[str, Any] | None, str]:
    try:
        path = _binding_file(state_root, canonical_id)
    except PrepareConfigError:
        return None, "corrupt"
    document, status = _read_state_mapping(
        path,
        state_root / "executions",
        MAX_ATTEMPT_BYTES,
    )
    if status != "ok" or document is None:
        return None, status
    binding = _validated_binding(document, canonical_id)
    if binding is None:
        return None, "corrupt"
    return binding, "ok"


def _write_binding(state_root: Path, binding: Mapping[str, Any]) -> None:
    canonical = str(binding["automation_execution_id"])
    path = _binding_file(state_root, canonical)
    _atomic_json(path, binding)


def _binding_from_attempt(
    automation_execution_id: str,
    attempt: Mapping[str, Any],
) -> dict[str, Any]:
    period = str(attempt["period"])
    result = attempt.get("result") if isinstance(attempt.get("result"), Mapping) else {}
    authoritative = _valid_date(attempt.get("authoritative_date"))
    if authoritative is None:
        authoritative = _valid_date(result.get("authoritative_date"))
    batch_id = None
    if authoritative is not None and result.get("batch_id") == f"{period}/{authoritative}":
        batch_id = f"{period}/{authoritative}"
    return {
        "schema": SCHEMA,
        "automation_execution_id": automation_execution_id,
        "period": period,
        "prepared_execution_id": attempt["execution_id"],
        "started_hkt_date": attempt["started_hkt_date"],
        "authoritative_date": authoritative,
        "batch_id": batch_id,
        "hashes": _copy_hashes(result.get("hashes")),
    }


def _merge_binding_metadata(
    binding: Mapping[str, Any],
    result: Mapping[str, Any],
) -> dict[str, Any]:
    updated = dict(binding)
    if result.get("execution_id") != binding["prepared_execution_id"]:
        return updated
    if result.get("period") != binding["period"]:
        return updated
    if result.get("started_hkt_date") != binding["started_hkt_date"]:
        return updated
    authoritative = _valid_date(result.get("authoritative_date"))
    if authoritative is not None:
        updated["authoritative_date"] = authoritative
        expected = f"{binding['period']}/{authoritative}"
        if result.get("batch_id") == expected:
            updated["batch_id"] = expected
    hashes = _copy_hashes(result.get("hashes"))
    if hashes is not None:
        updated["hashes"] = hashes
    return updated


def _remember_binding(
    state_root: Path,
    canonical_id: str,
    result: Mapping[str, Any],
) -> None:
    binding, status = _load_binding(state_root, canonical_id)
    if binding is None or status != "ok":
        return
    updated = _merge_binding_metadata(binding, result)
    if updated != binding:
        _write_binding(state_root, updated)


def _with_execution(result: Mapping[str, Any], automation_execution_id: str) -> dict[str, Any]:
    payload = dict(result)
    payload["automation_execution_id"] = automation_execution_id
    return payload


def _load_bound_attempt(
    state_root: Path,
    binding: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    period = str(binding["period"])
    started = str(binding["started_hkt_date"])
    parent = state_root / "attempts" / period
    document, status = _read_state_mapping(
        _attempt_path(state_root, period, started),
        parent,
        MAX_ATTEMPT_BYTES,
    )
    if status == "missing":
        return None, "attempt_missing"
    if status != "ok" or document is None:
        return None, "attempt_corrupt"
    if (
        document.get("execution_id") != binding["prepared_execution_id"]
        or document.get("period") != period
        or document.get("started_hkt_date") != started
    ):
        return None, "attempt_mismatch"
    if not _attempt_identity_ok(document, period):
        return None, "attempt_corrupt"
    return document, None


def _bind_attempt(
    state_root: Path,
    canonical_id: str,
    period: str,
    attempt: Mapping[str, Any],
) -> None:
    if not _attempt_identity_ok(attempt, period):
        raise PrepareConfigError("state record must be a regular file")
    if attempt.get("started_hkt_date") != _valid_date(attempt.get("started_hkt_date")):
        raise PrepareConfigError("state record must be a regular file")
    _write_binding(state_root, _binding_from_attempt(canonical_id, attempt))


def _bind_blocked_attempt(
    state_root: Path,
    canonical_id: str,
    period: str,
    blocked: Mapping[str, Any],
) -> None:
    started = _valid_date(blocked.get("started_hkt_date"))
    prepared = blocked.get("execution_id")
    if started is None or not _hex32(prepared) or blocked.get("period") != period:
        return
    parent = state_root / "attempts" / period
    document, status = _read_state_mapping(
        _attempt_path(state_root, period, started),
        parent,
        MAX_ATTEMPT_BYTES,
    )
    if status != "ok" or document is None:
        return
    if document.get("execution_id") != prepared or document.get("started_hkt_date") != started:
        return
    if not _attempt_identity_ok(document, period):
        return
    _bind_attempt(state_root, canonical_id, period, document)


def prepare_execution_inputs(
    config: PrepareConfig,
    period: str,
    automation_execution_id: str,
    *,
    now: datetime | None = None,
    runner: JsonCommandRunner | None = None,
    env_builder: NonarchiveEnvBuilder | None = None,
    mail_bundle: Mapping[str, Any] | None = None,
    backend_base_url: str = "",
    admin_token: str = "",
    reuse_only: bool = False,
) -> dict[str, Any]:
    """Bind one automation execution to one prepared attempt, then prepare it.

    The binding is written before mail is consumed. A second call for the same
    execution reuses that attempt and never selects another date. The same
    execution with the other period returns ``period_mismatch`` and does not
    collect. ``execution_id`` in the result remains the prepared attempt id.
    When ``reuse_only=True``, binds and returns any already-complete covering
    batch without starting a new mail collection, or returns
    ``mail_fetch_required`` when fresh mail collection/resume is needed.
    Formal prepare NEVER accepts Gmail-production shadow bundles (those must use
    ``run_shadow_compare_inputs``).
    """

    checked = validate_config(config)
    selected = _normalize_period(period)
    current = now if now is not None else datetime.now(HKT)
    if current.tzinfo is None:
        raise PrepareConfigError("now must be timezone-aware")
    canonical = _canonical_automation_id(automation_execution_id)
    if canonical is None:
        return _execution_refusal(
            "invalid_automation_execution",
            period=selected,
            automation_execution_id=None,
        )
    if _is_gmail_prod_shadow_bundle(mail_bundle):
        return _execution_refusal(
            "invalid_mail_bundle",
            period=selected,
            automation_execution_id=canonical,
        )
    command_runner = runner or run_json_command
    builder = env_builder or build_nonarchive_subprocess_env
    try:
        _mkdir(checked.state_root)
        with _execution_lock(checked.state_root, canonical):
            with _period_lock(checked.state_root, selected):
                return _prepare_bound_execution(
                    checked,
                    selected,
                    canonical,
                    current,
                    command_runner,
                    builder,
                    mail_bundle=mail_bundle,
                    backend_base_url=backend_base_url,
                    admin_token=admin_token,
                    reuse_only=reuse_only,
                )
    except (OSError, PrepareConfigError):
        return _execution_refusal(
            "state_unreadable",
            period=selected,
            automation_execution_id=canonical,
        )


def run_shadow_compare_inputs(
    config: PrepareConfig,
    period: str,
    automation_execution_id: str,
    *,
    now: datetime | None = None,
    runner: JsonCommandRunner | None = None,
    env_builder: NonarchiveEnvBuilder | None = None,
    mail_bundle: Mapping[str, Any] | None = None,
    backend_base_url: str = "",
    admin_token: str = "",
    shadow_failure: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run isolated Feishu shadow scan + epoch check + report write AFTER formal Gmail prepare.

    Holds ONLY ``_shadow_lock`` (NEVER ``_execution_lock`` or ``_period_lock``), runs in its
    own separate subprocess with its own deadline, reads formal outputs strictly read-only,
    and writes ONLY to ``shadow_state`` and ``shadow_reports``. Never alters formal
    digest/TMTB status, attempt files, or snapshots.
    """
    checked = validate_config(config)
    selected = _normalize_period(period)
    current = now if now is not None else datetime.now(HKT)
    if current.tzinfo is None:
        raise PrepareConfigError("now must be timezone-aware")
    canonical = _canonical_automation_id(automation_execution_id)
    if canonical is None:
        return {
            "ok": False,
            "code": "invalid_automation_execution",
            "period": selected,
            "automation_execution_id": None,
        }
    command_runner = runner or run_json_command
    builder = env_builder or build_nonarchive_subprocess_env
    state_root = checked.state_root
    shadow_backend = str(
        (shadow_failure.get("ingest_backend") if isinstance(shadow_failure, Mapping) else "")
        or ((mail_bundle or {}).get("ingest_backend") if isinstance(mail_bundle, Mapping) else "")
        or "shadow_compare"
    ).strip() or "shadow_compare"

    def _find_existing_report_date(exec_id_str: str) -> str:
        data_root = _research_data_root_for_config(checked)
        if data_root is None:
            return ""
        rep_dir = data_root / "state" / "mail-ingest" / "shadow_reports"
        safe_eid = re.sub(r"[^A-Za-z0-9_.-]+", "_", exec_id_str)[:64]
        if not safe_eid or not rep_dir.is_dir():
            return ""
        for p in sorted(rep_dir.glob(f"shadow_*_{selected}_{safe_eid}.json")):
            m = re.match(r"^shadow_(\d{4}-\d{2}-\d{2})_", p.name)
            if m:
                return m.group(1)
        return ""

    try:
        _mkdir(state_root)
        with _shadow_lock(state_root, selected):
            known_date: str = ""
            # Invalidate any prior green verdict for this execution_id immediately on run/rerun start.
            existing_rep_date = _find_existing_report_date(canonical)
            if not _record_shadow_execution_verdict(
                checked,
                execution_id=canonical,
                verdict="running",
                ok=False,
                all_green=False,
                report_written=False,
                reason="shadow_run_in_progress",
                all_green_reasons=["shadow_run_in_progress"],
                period=selected,
                date_str=existing_rep_date,
                ingest_backend=shadow_backend,
                report_sha256="",
            ):
                if existing_rep_date:
                    _ensure_failed_shadow_report_on_disk(
                        checked,
                        date_str=existing_rep_date,
                        period=selected,
                        ingest_backend=shadow_backend,
                        reason="shadow_verdict_write_failed",
                        execution_id=canonical,
                        overwrite=True,
                    )
                return {
                    "ok": False,
                    "code": "shadow_verdict_write_failed",
                    "reason": "shadow_verdict_write_failed",
                    "error": "Could not invalidate prior shadow execution verdict before starting.",
                    "period": selected,
                    "automation_execution_id": canonical,
                }

            def _reject_shadow(
                code: str,
                error: str,
                *,
                reason: str | None = None,
                phase: object = None,
            ) -> dict[str, Any]:
                eff_reason = str(reason or code).strip() or code
                rej_date = known_date or _find_existing_report_date(canonical)
                report_overwritten = False
                if rej_date:
                    ok_w, _err_w = _ensure_failed_shadow_report_on_disk(
                        checked,
                        date_str=rej_date,
                        period=selected,
                        ingest_backend=shadow_backend,
                        reason=eff_reason,
                        execution_id=canonical,
                        overwrite=True,
                    )
                    report_overwritten = bool(ok_w)
                _record_shadow_execution_verdict(
                    checked,
                    execution_id=canonical,
                    verdict="rejected",
                    ok=False,
                    all_green=False,
                    report_written=report_overwritten,
                    reason=eff_reason,
                    all_green_reasons=[eff_reason],
                    period=selected,
                    date_str=rej_date,
                    ingest_backend=shadow_backend,
                )
                payload: dict[str, Any] = {
                    "ok": False,
                    "code": code,
                    "reason": eff_reason,
                    "error": error,
                    "period": selected,
                    "automation_execution_id": canonical,
                }
                if phase is not None:
                    payload["phase"] = phase
                return payload

            binding, b_status = _load_binding(state_root, canonical)
            if b_status == "missing":
                return _reject_shadow(
                    "binding_missing",
                    "The execution binding does not exist; formal prepare has not completed for this execution.",
                )
            if b_status != "ok" or binding is None:
                return _reject_shadow(
                    "binding_corrupt",
                    "The execution binding could not be validated.",
                )
            raw_b_date = _valid_date(binding.get("authoritative_date"))
            if raw_b_date:
                known_date = raw_b_date
            if binding.get("period") != selected:
                return _reject_shadow(
                    "binding_period_mismatch",
                    "The requested period does not match the bound execution.",
                )
            attempt, err = _load_bound_attempt(state_root, binding)
            if err is not None or attempt is None:
                code = err or "attempt_missing"
                return _reject_shadow(
                    code,
                    "The bound formal attempt could not be loaded.",
                )

            phase = attempt.get("phase")
            result_section = attempt.get("result")
            if (
                phase != "complete"
                or not isinstance(result_section, Mapping)
                or result_section.get("ok") is not True
            ):
                return _reject_shadow(
                    "formal_batch_incomplete",
                    "The bound formal batch has not completed yet.",
                    reason=f"formal_batch_incomplete:{phase or 'unknown'}",
                    phase=phase,
                )

            raw_binding_date = binding.get("authoritative_date")
            binding_date = _valid_date(raw_binding_date)
            if raw_binding_date is not None and binding_date is None:
                return _reject_shadow(
                    "formal_batch_incomplete",
                    "The execution binding does not have a valid authoritative date.",
                    reason="authoritative_date_invalid",
                    phase=phase,
                )
            date_str, date_err = _resolve_authoritative_date(attempt, result_section)
            if date_str is not None:
                known_date = date_str
            if date_str is None or (binding_date is not None and binding_date != date_str):
                return _reject_shadow(
                    "formal_batch_incomplete",
                    "The bound formal batch does not have a matching authoritative date.",
                    reason=date_err or "authoritative_date_mismatch",
                    phase=phase,
                )

            if not _hashes_match(state_root, attempt, expected_date=date_str):
                return _reject_shadow(
                    "snapshot_hash_mismatch",
                    "The archived formal batch snapshots failed integrity verification.",
                    phase=phase,
                )
            binding_hashes = binding.get("hashes")
            result_hashes = result_section.get("hashes")
            if (
                isinstance(binding_hashes, Mapping)
                and isinstance(result_hashes, Mapping)
                and binding_hashes.get("input_sha256") != result_hashes.get("input_sha256")
            ):
                return _reject_shadow(
                    "snapshot_hash_mismatch",
                    "The execution binding hash does not match the archived formal batch.",
                    phase=phase,
                )

            batch_dir = _batch_dir(state_root, selected, date_str)
            archived_digest = batch_dir / "digest_source.json"
            digest_section = attempt.get("digest") if isinstance(attempt.get("digest"), Mapping) else {}
            formal_digest_path: Path | None = None
            formal_empty_shift = False
            formal_coverage: Mapping[str, Any] | None = _sanitize_mail_fetch(
                digest_section.get("mail_fetch")
            )
            recorded_digest_sha = (
                result_hashes.get("digest_source_sha256")
                if isinstance(result_hashes, Mapping)
                else None
            )
            digest_outcome = digest_section.get("outcome")
            if digest_outcome == DIGEST_EMPTY_STATUS and not recorded_digest_sha:
                if formal_coverage is None:
                    return _reject_shadow(
                        "empty_shift_coverage_missing",
                        "The bound empty formal shift does not have persisted mail_fetch coverage.",
                        phase=phase,
                    )
                formal_empty_shift = True
            elif (
                isinstance(recorded_digest_sha, str)
                and recorded_digest_sha.strip()
                and archived_digest.is_file()
                and not archived_digest.is_symlink()
            ):
                formal_digest_path = archived_digest
                if digest_outcome == "reused_existing" and formal_coverage is None:
                    # Do not fall back to the archived digest's stale mail_fetch when the current
                    # reused_existing run lacked valid coverage; force prod_coverage_missing.
                    formal_coverage = {}
            else:
                return _reject_shadow(
                    "formal_archive_missing",
                    "The bound formal batch does not have an archived digest_source.json.",
                    phase=phase,
                )
            shadow_state = _run_isolated_shadow_subprocess(
                checked,
                state_root,
                None,
                period=selected,
                date_str=date_str,
                exec_ident=canonical,
                runner=command_runner,
                env_builder=builder,
                mail_bundle=mail_bundle,
                backend_base_url=backend_base_url,
                admin_token=admin_token,
                shadow_failure=shadow_failure,
                formal_digest_path=formal_digest_path,
                formal_empty_shift=formal_empty_shift,
                formal_coverage=formal_coverage,
                persist_attempt=False,
            )
            return {
                "ok": True,
                "period": selected,
                "automation_execution_id": canonical,
                "shadow_compare": shadow_state,
            }
    except Exception as exc:
        logger.warning(
            "run_shadow_compare_inputs failed (period=%s, err=%s)",
            selected,
            type(exc).__name__,
        )
        _record_shadow_execution_verdict(
            checked,
            execution_id=canonical,
            verdict="unconfirmed",
            ok=False,
            all_green=False,
            report_written=False,
            reason="shadow_compare_unavailable",
            all_green_reasons=["shadow_compare_unavailable"],
            period=selected,
            date_str=_find_existing_report_date(canonical),
            ingest_backend=shadow_backend,
        )
        return {
            "ok": False,
            "code": "shadow_compare_unavailable",
            "period": selected,
            "automation_execution_id": canonical,
        }


def _attempt_needs_mail_fetch(
    config: PrepareConfig,
    attempt: dict[str, Any],
) -> bool:
    """Return True only when resuming ``attempt`` still needs fresh mail credentials.

    An attempt whose mail phase already persisted (``phase == "complete"``,
    ``_mail_terminal(attempt)`` such as ``digest_finished`` / ``tmtb_claimed``
    waiting only on TMTB, or a fresh committed formal/candidate digest file on disk)
    can finish/reuse via ``_resume`` without fetching Feishu mail tokens.
    A ``revoked`` attempt with no reusable mail still returns ``True`` so a reconnected
    owner can fetch fresh mail credentials and resume.
    """
    if attempt.get("phase") == "complete":
        return False
    digest_obj = attempt.get("digest")
    if isinstance(digest_obj, dict) and digest_obj.get("still_running"):
        _clear_dead_pid(digest_obj)
        if digest_obj.get("still_running"):
            return False
    if _mail_terminal(attempt):
        return False
    doc, _raw, kind, _error = _select_digest(config, attempt, None)
    if kind == "file" and doc is not None:
        return False
    if not _attempt_uses_feishu_production(attempt):
        return False
    return True


def _caller_uses_feishu_production(
    mail_bundle: Mapping[str, Any] | None,
    *,
    reuse_only: bool = False,
) -> bool:
    if reuse_only:
        return True
    return (
        mail_bundle is not None
        and _mail_production_source(mail_bundle) in _FEISHU_PRODUCTION_SOURCES
    )


def _is_incompatible_incomplete_feishu_attempt(
    attempt: dict[str, Any],
    *,
    caller_is_feishu_prod: bool,
) -> bool:
    """True when a Gmail-mode caller (``legacy_gws`` or shadow mode) encounters an
    incomplete Feishu-production attempt from the same shift (including ``still_running``).

    Gmail modes MUST NOT scan, promote, mutate, or delete Feishu candidate snapshots or
    incomplete Feishu attempts; any incomplete Feishu attempt is logged and ignored so a
    fresh Gmail attempt runs cleanly, while already-completed shifts are still reused.
    """
    if caller_is_feishu_prod or not _attempt_uses_feishu_production(attempt):
        return False
    if attempt.get("phase") == "complete":
        return False
    logger.info(
        "Ignoring incomplete Feishu-production attempt in Gmail mode "
        "(period=%s, started=%s, phase=%s, still_running=%s, source=%s); starting fresh Gmail attempt",
        attempt.get("period"),
        attempt.get("started_hkt_date"),
        attempt.get("phase"),
        bool((attempt.get("digest") or {}).get("still_running"))
        if isinstance(attempt.get("digest"), Mapping)
        else False,
        attempt.get("mail_production_source"),
    )
    return True


def _prepare_bound_execution(
    config: PrepareConfig,
    period: str,
    canonical_id: str,
    now: datetime,
    runner: JsonCommandRunner,
    env_builder: NonarchiveEnvBuilder,
    *,
    mail_bundle: Mapping[str, Any] | None = None,
    backend_base_url: str = "",
    admin_token: str = "",
    reuse_only: bool = False,
) -> dict[str, Any]:
    state_root = config.state_root
    caller_is_feishu_prod = _caller_uses_feishu_production(mail_bundle, reuse_only=reuse_only)
    binding, status = _load_binding(state_root, canonical_id)
    if status == "corrupt":
        return _execution_refusal(
            "binding_corrupt",
            period=period,
            automation_execution_id=canonical_id,
        )
    if binding is not None:
        if binding["period"] != period:
            return _execution_refusal(
                "period_mismatch",
                period=period,
                automation_execution_id=canonical_id,
            )
        attempt, error = _load_bound_attempt(state_root, binding)
        if error is not None or attempt is None:
            return _execution_refusal(
                error or "attempt_corrupt",
                period=period,
                automation_execution_id=canonical_id,
            )
        if not _is_incompatible_incomplete_feishu_attempt(
            attempt, caller_is_feishu_prod=caller_is_feishu_prod
        ):
            if reuse_only and _attempt_needs_mail_fetch(config, attempt):
                return _execution_refusal(
                    "mail_fetch_required",
                    period=period,
                    automation_execution_id=canonical_id,
                )
            if mail_bundle is None:
                if caller_is_feishu_prod:
                    result = _resume(
                        config,
                        state_root,
                        attempt,
                        runner,
                        env_builder,
                        allow_feishu_recovery=True,
                    )
                else:
                    result = _resume(config, state_root, attempt, runner, env_builder)
            else:
                result = _resume(
                    config,
                    state_root,
                    attempt,
                    runner,
                    env_builder,
                    mail_bundle=mail_bundle,
                    backend_base_url=backend_base_url,
                    admin_token=admin_token,
                    automation_execution_id=canonical_id,
                    allow_feishu_recovery=caller_is_feishu_prod,
                )
            _remember_binding(state_root, canonical_id, result)
            return _with_execution(result, canonical_id)

    blocked = _reconcile_running_digests(
        state_root, period, caller_is_feishu_prod=caller_is_feishu_prod
    )
    if blocked is not None:
        _bind_blocked_attempt(state_root, canonical_id, period, blocked)
        return _with_execution(blocked, canonical_id)
    existing = _covering_attempt(state_root, period, hong_kong_date(now))
    if existing is not None:
        if not _attempt_identity_ok(existing, period):
            return _execution_refusal(
                "attempt_corrupt",
                period=period,
                automation_execution_id=canonical_id,
            )
        if not _is_incompatible_incomplete_feishu_attempt(
            existing, caller_is_feishu_prod=caller_is_feishu_prod
        ):
            if reuse_only and _attempt_needs_mail_fetch(config, existing):
                return _execution_refusal(
                    "mail_fetch_required",
                    period=period,
                    automation_execution_id=canonical_id,
                )
            _bind_attempt(state_root, canonical_id, period, existing)
            if mail_bundle is None:
                if caller_is_feishu_prod:
                    result = _resume(
                        config,
                        state_root,
                        existing,
                        runner,
                        env_builder,
                        allow_feishu_recovery=True,
                    )
                else:
                    result = _resume(config, state_root, existing, runner, env_builder)
            else:
                result = _resume(
                    config,
                    state_root,
                    existing,
                    runner,
                    env_builder,
                    mail_bundle=mail_bundle,
                    backend_base_url=backend_base_url,
                    admin_token=admin_token,
                    automation_execution_id=canonical_id,
                    allow_feishu_recovery=caller_is_feishu_prod,
                )
            _remember_binding(state_root, canonical_id, result)
            return _with_execution(result, canonical_id)

    if reuse_only:
        return _execution_refusal(
            "mail_fetch_required",
            period=period,
            automation_execution_id=canonical_id,
        )

    def on_persisted(attempt: dict[str, Any]) -> None:
        _bind_attempt(state_root, canonical_id, period, attempt)

    result = _begin(
        config,
        state_root,
        period,
        now,
        runner,
        env_builder,
        on_persisted=on_persisted,
        mail_bundle=mail_bundle,
        backend_base_url=backend_base_url,
        admin_token=admin_token,
        automation_execution_id=canonical_id,
    )
    _remember_binding(state_root, canonical_id, result)
    return _with_execution(result, canonical_id)


def get_execution_binding(state_root: Path, automation_execution_id: str) -> dict[str, Any]:
    """Return one execution binding. Missing and corrupt records do not collect."""

    root = _as_dir(_as_absolute(state_root, "state_root"), "state_root", must_exist=True)
    canonical = _canonical_automation_id(automation_execution_id)
    if canonical is None:
        return _binding_refusal("invalid_automation_execution", None)
    try:
        binding, status = _load_binding(root, canonical)
    except OSError:
        return _binding_refusal("binding_corrupt", canonical)
    if binding is None:
        code = "binding_missing" if status == "missing" else "binding_corrupt"
        return _binding_refusal(code, canonical)
    payload = dict(binding)
    payload["ok"] = True
    payload["code"] = "ok"
    return payload


def _lookup_attempt(state_root: Path, period: str, date_value: str) -> dict[str, Any] | None:
    direct = _load_state_json(_attempt_path(state_root, period, date_value), MAX_ATTEMPT_BYTES)
    if direct is not None:
        return direct
    index = _load_state_json(_index_path(state_root, period, date_value), MAX_ATTEMPT_BYTES)
    if index is not None:
        owner_date = _valid_date(index.get("started_hkt_date"))
        if owner_date is not None:
            owner = _load_state_json(_attempt_path(state_root, period, owner_date), MAX_ATTEMPT_BYTES)
            if owner is not None:
                return owner
    previous = _load_state_json(
        _attempt_path(state_root, period, _previous_date(date_value)),
        MAX_ATTEMPT_BYTES,
    )
    if previous is not None and previous.get("authoritative_date") == date_value:
        return previous
    return None


def status_inputs(
    state_root: Path,
    period: str,
    *,
    date: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read metadata for one batch. Does not fetch mail or open unrelated paths."""

    root = _as_dir(_as_absolute(state_root, "state_root"), "state_root", must_exist=True)
    selected = _normalize_period(period)
    if date is None:
        date_value = hong_kong_date(now)
    else:
        date_value = _valid_date(date)
        if date_value is None:
            raise PrepareConfigError("date must be YYYY-MM-DD")
    attempt = _lookup_attempt(root, selected, date_value)
    if attempt is None:
        return {
            "schema": SCHEMA,
            "ok": False,
            "usable": False,
            "preparation_status": "absent",
            "reason": "no_record",
            "period": selected,
            "started_hkt_date": None,
            "authoritative_date": None,
            "execution_id": None,
            "digest_outcome": None,
            "digest_invoked": False,
            "tmtb_invoked": False,
            "reused": False,
            "emails_count": None,
            "priority_senders": None,
            "funda": None,
            "image_backlog": None,
            "tmtb": None,
            "hashes": None,
            "batch_id": None,
        }
    shadow_date = str(attempt.get("authoritative_date") or attempt["started_hkt_date"])
    shadow_state = _load_shadow_state(root, selected, shadow_date)
    if not isinstance(shadow_state, dict) and isinstance(attempt.get("shadow_compare"), dict):
        shadow_state = dict(attempt["shadow_compare"])

    if attempt.get("phase") == "complete" and not _hashes_match(root, attempt):
        public = _public_from_attempt(attempt, digest_invoked=False, tmtb_invoked=False, reused=False)
        public["ok"] = False
        public["usable"] = False
        public["preparation_status"] = "snapshot_hash_mismatch"
        public["reason"] = "snapshot_hash_mismatch"
        public["hashes"] = None
        if isinstance(shadow_state, dict):
            public["shadow_compare"] = dict(shadow_state)
        return public
    public = _public_from_attempt(attempt, digest_invoked=False, tmtb_invoked=False, reused=False)
    if isinstance(shadow_state, dict):
        public["shadow_compare"] = dict(shadow_state)
    return public


def read_inputs(
    state_root: Path,
    period: str,
    *,
    date: str | None = None,
    now: datetime | None = None,
    max_bytes: int = DEFAULT_READ_MAX_BYTES,
) -> dict[str, Any]:
    """Return one saved batch. ``max_bytes`` bounds the pretty JSON ``_emit`` writes."""

    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not 1 <= max_bytes <= HARD_READ_MAX_BYTES:
        raise PrepareConfigError("max_bytes is outside 1..67108864")
    public = status_inputs(state_root, period, date=date, now=now)
    if public["preparation_status"] != "ready" and public["preparation_status"] != "ready_degraded":
        public["emails"] = None
        public["tmtb_docs"] = None
        public["pending_snippets"] = None
        public["truncated"] = False
        return public
    root = _as_dir(_as_absolute(state_root, "state_root"), "state_root", must_exist=True)
    authoritative = public.get("authoritative_date")
    if not isinstance(authoritative, str):
        public["ok"] = False
        public["reason"] = "not_ready"
        return public
    directory = _batch_dir(root, str(public["period"]), authoritative)
    try:
        emails_raw = _read_regular_bytes(directory / "emails.json", MAX_JSON_BYTES)
        tmtb_raw = _read_regular_bytes(directory / "tmtb.json", MAX_JSON_BYTES)
    except _OutputRejected:
        public["ok"] = False
        public["usable"] = False
        public["preparation_status"] = "snapshot_hash_mismatch"
        public["reason"] = "snapshot_hash_mismatch"
        public["emails"] = None
        public["tmtb_docs"] = None
        public["pending_snippets"] = None
        return public
    try:
        emails = json.loads(emails_raw.decode("utf-8"))
        tmtb_doc = json.loads(tmtb_raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        public["ok"] = False
        public["usable"] = False
        public["preparation_status"] = "unresolved"
        public["reason"] = "snapshot_unreadable"
        public["emails"] = None
        public["tmtb_docs"] = None
        public["pending_snippets"] = None
        public["truncated"] = False
        return public
    if not isinstance(emails, list) or not isinstance(tmtb_doc, dict):
        public["ok"] = False
        public["usable"] = False
        public["preparation_status"] = "unresolved"
        public["reason"] = "snapshot_unreadable"
        public["emails"] = None
        public["tmtb_docs"] = None
        public["pending_snippets"] = None
        public["truncated"] = False
        return public
    docs = tmtb_doc.get("docs")
    pending = tmtb_doc.get("pending_snippets")
    payload = dict(public)
    payload["emails"] = emails
    payload["tmtb_docs"] = docs if isinstance(docs, list) else []
    payload["pending_snippets"] = pending if isinstance(pending, list) else []
    payload["truncated"] = False
    size = _fit_response_bytes(payload)
    if size > max_bytes:
        withheld = dict(public)
        withheld["ok"] = False
        withheld["usable"] = False
        withheld["preparation_status"] = "content_exceeds_bound"
        withheld["reason"] = "content_exceeds_bound"
        withheld["emails"] = None
        withheld["tmtb_docs"] = None
        withheld["pending_snippets"] = None
        withheld["truncated"] = True
        withheld["bytes"] = size
        return withheld
    return payload


def _serialized_response(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _fit_response_bytes(payload: dict[str, Any]) -> int:
    """Set ``bytes`` to the UTF-8 length of the exact ``_emit`` text that contains it."""

    size = 0
    for _ in range(8):
        payload["bytes"] = size
        measured = len(_serialized_response(payload).encode("utf-8"))
        if measured == size:
            return size
        size = measured
    payload["bytes"] = size
    measured = len(_serialized_response(payload).encode("utf-8"))
    if measured != size:
        payload["bytes"] = measured
        measured = len(_serialized_response(payload).encode("utf-8"))
        if measured == payload["bytes"]:
            return measured
    return int(payload["bytes"])


def _emit(payload: Mapping[str, Any]) -> None:
    sys.stdout.write(_serialized_response(payload))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="market_digest_inputs")
    sub = parser.add_subparsers(dest="command", required=True)

    prepare = sub.add_parser("prepare", help="Fetch one AM or PM batch, or return the saved batch")
    prepare.add_argument("--period", required=True, choices=["AM", "PM"])
    prepare.add_argument("--config", type=Path)
    prepare.add_argument("--state-root", type=Path)
    prepare.add_argument("--skill-dir", type=Path)
    prepare.add_argument("--tmtb-script", type=Path)
    prepare.add_argument("--python", type=Path)
    prepare.add_argument("--repo-root", type=Path)
    prepare.add_argument("--digest-output-dir", type=Path)
    prepare.add_argument("--tmtb-output-dir", type=Path)
    prepare.add_argument("--timeout-seconds", type=float)

    status = sub.add_parser("status", help="Print safe metadata and hashes")
    status.add_argument("--period", required=True, choices=["AM", "PM"])
    status.add_argument("--state-root", type=Path, required=True)
    status.add_argument("--date")

    read = sub.add_parser("read", help="Print one saved batch for the research step")
    read.add_argument("--period", required=True, choices=["AM", "PM"])
    read.add_argument("--state-root", type=Path, required=True)
    read.add_argument("--date")
    read.add_argument("--max-bytes", type=int)
    return parser


def main(
    argv: list[str] | None = None,
    *,
    runner: JsonCommandRunner | None = None,
    env_builder: NonarchiveEnvBuilder | None = None,
    now: datetime | None = None,
) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if code in {0, None}:
            return 0
        return 1
    try:
        if args.command == "prepare":
            config = load_prepare_config(
                config_path=args.config,
                state_root=args.state_root,
                skill_dir=args.skill_dir,
                tmtb_script=args.tmtb_script,
                python_executable=args.python,
                repo_root=args.repo_root,
                digest_output_dir=args.digest_output_dir,
                tmtb_output_dir=args.tmtb_output_dir,
                timeout_seconds=args.timeout_seconds,
            )
            result = prepare_inputs(
                config,
                args.period,
                now=now,
                runner=runner,
                env_builder=env_builder,
            )
            _emit(result)
            if result.get("preparation_status") in {"ready", "ready_degraded"}:
                return 0
            return 2
        if args.command == "status":
            result = status_inputs(args.state_root, args.period, date=args.date, now=now)
            _emit(result)
            if result.get("preparation_status") == "absent":
                return 2
            return 0
        result = read_inputs(
            args.state_root,
            args.period,
            date=args.date,
            now=now,
            max_bytes=args.max_bytes if args.max_bytes is not None else DEFAULT_READ_MAX_BYTES,
        )
        _emit(result)
        return 0 if result.get("ok") else 2
    except PrepareConfigError as exc:
        _emit({"ok": False, "error": "config", "reason": str(exc)})
        return 1
    except Exception as exc:
        _emit({"ok": False, "error": "internal", "reason": type(exc).__name__})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
