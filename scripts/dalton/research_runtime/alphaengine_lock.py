"""Shared AlphaEngine exclusive owner lock, ownership journal, and handoff receipt helpers (§6.5 (3) #3).

Pure Python standard library so both `scripts/dalton/researchdata_bridge.py` (`:8960`) and
`scripts/dalton/research_runtime/host_connectors/alphaengine.py` (`:8951`) share the exact
same `.alphaengine.owner.lock`, `handoff-journal.json` (`alphaengine_target_owner`),
and persisted prepare-handoff receipt contract.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any

OWNER_LEGACY_BRIDGE: str = "legacy_bridge_8960"
OWNER_RESEARCH_HOST: str = "research_host_8951"
VALID_ALPHAENGINE_OWNERS: frozenset[str] = frozenset(
    {OWNER_LEGACY_BRIDGE, OWNER_RESEARCH_HOST}
)

DEFAULT_OWNERSHIP_REL_PATH = Path(
    "var/dalton/cutover-snapshots/research-host/handoff-journal.json"
)
DEFAULT_ALPHAENGINE_CACHE_DIR = Path("~/Library/Caches/dalton-researchdata-bridge")
DEFAULT_ALPHAENGINE_CACHE_FILENAME = "alphaengine_search_cache.sqlite3"
DEFAULT_BRIDGE_USAGE_FILE = Path("~/.cache/dalton/bridge-usage.json")
DEFAULT_ALPHAENGINE_USAGE_FILE = Path("~/Library/Logs/alphaengine_usage.jsonl")
DEFAULT_ALPHAENGINE_QUERY_LOG_DIR = Path("~/Library/Logs/alphaengine_search_queries")


class AlphaEngineLockBusyError(RuntimeError):
    """Raised when `.alphaengine.owner.lock` is already held by another owner process."""


class AlphaEngineStandbyError(RuntimeError):
    """Raised when an AlphaEngine service is in standby or does not hold `.alphaengine.owner.lock`."""


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _fsync_dir(dir_path: Path) -> None:
    try:
        dir_fd = os.open(str(dir_path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass


def _write_json_atomic(path: Path, payload: Mapping[str, Any], *, prefix: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=prefix,
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(dict(payload), fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        _fsync_dir(path.parent)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return path


def resolve_ownership_file(
    *,
    ownership_file: Path | str | None = None,
    repo_root: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the canonical `handoff-journal.json` path shared by `:8960` and `:8951`."""
    if ownership_file is not None and str(ownership_file).strip():
        return Path(ownership_file).expanduser().resolve()
    env = os.environ if environ is None else environ
    explicit = (
        str(env.get("DALTON_ALPHAENGINE_OWNERSHIP_FILE") or "").strip()
        or str(env.get("DALTON_HOST_OWNERSHIP_FILE") or "").strip()
        or str(env.get("DALTON_GUIDEPOINT_OWNERSHIP_FILE") or "").strip()
    )
    if explicit:
        return Path(explicit).expanduser().resolve()
    root = (
        Path(repo_root).expanduser().resolve()
        if repo_root is not None and str(repo_root).strip()
        else _default_repo_root()
    )
    return (root / DEFAULT_OWNERSHIP_REL_PATH).resolve()


def resolve_alphaengine_asset_paths(
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Path]:
    """Resolve all four shared AlphaEngine disk asset paths + lock/receipt paths canonically (§6.5 (3) #3)."""
    env = os.environ if environ is None else environ
    cache_dir_raw = str(env.get("DALTON_BRIDGE_CACHE_DIR") or "").strip()
    cache_dir = (
        Path(cache_dir_raw).expanduser().resolve()
        if cache_dir_raw
        else DEFAULT_ALPHAENGINE_CACHE_DIR.expanduser().resolve()
    )
    cache_db_raw = str(env.get("DALTON_ALPHAENGINE_CACHE_DB") or "").strip()
    cache_db = (
        Path(cache_db_raw).expanduser().resolve()
        if cache_db_raw
        else (cache_dir / DEFAULT_ALPHAENGINE_CACHE_FILENAME).resolve()
    )
    usage_file_raw = str(env.get("DALTON_BRIDGE_USAGE_FILE") or "").strip()
    usage_file = (
        Path(usage_file_raw).expanduser().resolve()
        if usage_file_raw
        else DEFAULT_BRIDGE_USAGE_FILE.expanduser().resolve()
    )
    ae_usage_raw = str(env.get("DALTON_ALPHAENGINE_USAGE_FILE") or "").strip()
    ae_usage_file = (
        Path(ae_usage_raw).expanduser().resolve()
        if ae_usage_raw
        else DEFAULT_ALPHAENGINE_USAGE_FILE.expanduser().resolve()
    )
    query_log_raw = str(env.get("DALTON_ALPHAENGINE_QUERY_LOG_DIR") or "").strip()
    query_log_dir = (
        Path(query_log_raw).expanduser().resolve()
        if query_log_raw
        else (ae_usage_file.parent / "alphaengine_search_queries").resolve()
    )
    return {
        "cache_db": cache_db,
        "usage_file": usage_file,
        "alphaengine_usage_file": ae_usage_file,
        "query_log_dir": query_log_dir,
        "owner_lock": resolve_alphaengine_lock_file(cache_db),
        "handoff_receipt": resolve_alphaengine_receipt_file(cache_db),
    }


def resolve_alphaengine_cache_db(
    *,
    cache_db: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    if cache_db is not None and str(cache_db).strip():
        return Path(cache_db).expanduser().resolve()
    return resolve_alphaengine_asset_paths(environ=environ)["cache_db"]


def resolve_alphaengine_lock_file(cache_db: Path | str) -> Path:
    """Return `<cache_dir>/.alphaengine.owner.lock` alongside `alphaengine_search_cache.sqlite3`."""
    return Path(cache_db).expanduser().resolve().parent / ".alphaengine.owner.lock"


def resolve_alphaengine_receipt_file(cache_db: Path | str) -> Path:
    """Return persisted prepare-handoff receipt path alongside `alphaengine_search_cache.sqlite3`."""
    return Path(cache_db).expanduser().resolve().parent / ".alphaengine.handoff-receipt.json"


def read_ownership_journal(
    *,
    ownership_file: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    path = resolve_ownership_file(ownership_file=ownership_file, environ=environ)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def read_alphaengine_target_owner(
    *,
    ownership_file: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
    default: str = OWNER_LEGACY_BRIDGE,
) -> str:
    """Read persisted `alphaengine_target_owner` from `handoff-journal.json` (defaults to `legacy_bridge_8960`)."""
    journal = read_ownership_journal(ownership_file=ownership_file, environ=environ)
    raw = str(journal.get("alphaengine_target_owner") or "").strip()
    if raw in VALID_ALPHAENGINE_OWNERS:
        return raw
    return default


def set_alphaengine_target_owner(
    target_owner: str,
    *,
    ownership_file: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
    extra_fields: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically update `alphaengine_target_owner` in `handoff-journal.json`."""
    cleaned = str(target_owner or "").strip()
    if cleaned not in VALID_ALPHAENGINE_OWNERS:
        raise ValueError(
            f"Invalid alphaengine_target_owner {target_owner!r}; expected one of {sorted(VALID_ALPHAENGINE_OWNERS)}"
        )
    current = read_ownership_journal(ownership_file=ownership_file, environ=environ)
    if extra_fields:
        current.update(extra_fields)
    current["alphaengine_target_owner"] = cleaned
    current["updated_at"] = datetime.now(timezone.utc).isoformat()
    path = resolve_ownership_file(ownership_file=ownership_file, environ=environ)
    _write_json_atomic(path, current, prefix=".handoff-journal.")
    return current


_RECEIPT_WRITE_LOCK = threading.Lock()
_ACTIVE_RECEIPT_WRITES: dict[str, int] = {}


def _begin_receipt_write(receipt_path: Path) -> str:
    key = str(receipt_path.expanduser().resolve())
    with _RECEIPT_WRITE_LOCK:
        _ACTIVE_RECEIPT_WRITES[key] = _ACTIVE_RECEIPT_WRITES.get(key, 0) + 1
    return key


def _end_receipt_write(key: str) -> None:
    with _RECEIPT_WRITE_LOCK:
        nxt = _ACTIVE_RECEIPT_WRITES.get(key, 0) - 1
        if nxt <= 0:
            _ACTIVE_RECEIPT_WRITES.pop(key, None)
        else:
            _ACTIVE_RECEIPT_WRITES[key] = nxt


def active_receipt_write_threads(cache_db: Path | str | None = None) -> int:
    """Return active in-process receipt write threads for `cache_db` (or total if None)."""
    with _RECEIPT_WRITE_LOCK:
        if cache_db is None:
            return sum(_ACTIVE_RECEIPT_WRITES.values())
        key = str(resolve_alphaengine_receipt_file(cache_db).expanduser().resolve())
        return int(_ACTIVE_RECEIPT_WRITES.get(key, 0))


def write_handoff_receipt_atomic(
    cache_db: Path | str,
    receipt: Mapping[str, Any],
) -> Path:
    """Atomically persist the prepare-handoff completion receipt alongside `cache_db` (mode 0600)."""
    receipt_path = resolve_alphaengine_receipt_file(cache_db)
    payload = dict(receipt)
    payload.setdefault("consumed", False)
    key = _begin_receipt_write(receipt_path)
    try:
        return _write_json_atomic(receipt_path, payload, prefix=".alphaengine-receipt.")
    finally:
        _end_receipt_write(key)


def read_handoff_receipt(cache_db: Path | str) -> dict[str, Any] | None:
    """Read the persisted prepare-handoff receipt, or None if missing/invalid."""
    receipt_path = resolve_alphaengine_receipt_file(cache_db)
    if not receipt_path.is_file():
        return None
    try:
        data = json.loads(receipt_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def is_handoff_receipt_valid(
    receipt: Mapping[str, Any] | None,
    *,
    expected_operation_id: str,
) -> bool:
    """Return True iff `receipt` is an unconsumed, sealed, busy==0 receipt matching `expected_operation_id`."""
    exp_op = str(expected_operation_id or "").strip()
    if not exp_op or not isinstance(receipt, Mapping):
        return False
    if receipt.get("consumed") is True or bool(str(receipt.get("consumed_at") or "").strip()):
        return False
    if str(receipt.get("operation_id") or "").strip() != exp_op:
        return False
    if receipt.get("sealed") is not True:
        return False
    try:
        busy = int(receipt.get("wal_checkpoint_busy", 1))
    except (TypeError, ValueError):
        return False
    return busy == 0


def consume_handoff_receipt_atomic(
    cache_db: Path | str,
    *,
    consumed_by: str,
    operation_id: str | None = None,
) -> dict[str, Any] | None:
    """Mark an existing handoff receipt as consumed so a subsequent crash MUST run WAL recovery."""
    receipt_path = resolve_alphaengine_receipt_file(cache_db)
    key = _begin_receipt_write(receipt_path)
    try:
        current = read_handoff_receipt(cache_db)
        if not isinstance(current, dict):
            return None
        updated = dict(current)
        updated["consumed"] = True
        updated["consumed_by"] = str(consumed_by or "").strip() or "unknown"
        updated["consumed_pid"] = os.getpid()
        updated["consumed_at"] = datetime.now(timezone.utc).isoformat()
        if operation_id:
            updated["consumed_operation_id"] = str(operation_id).strip()
        _write_json_atomic(receipt_path, updated, prefix=".alphaengine-receipt.")
        return updated
    finally:
        _end_receipt_write(key)


def inspect_lock_holder(cache_db: Path | str) -> dict[str, Any]:
    """Non-blocking probe of `.alphaengine.owner.lock` to see whether a live process holds it."""
    lock_file = resolve_alphaengine_lock_file(cache_db)
    if not lock_file.exists():
        return {"locked": False, "lock_file": str(lock_file), "meta": None}
    meta: dict[str, Any] | None = None
    try:
        raw = lock_file.read_text(encoding="utf-8").strip()
        if raw:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                meta = parsed
    except (OSError, ValueError):
        meta = None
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


class AlphaEngineOwnerLock:
    """Process-scoped exclusive `fcntl.flock` guard for AlphaEngine SQLite cache & usage ledgers."""

    def __init__(self, cache_db: Path | str, *, service_name: str = "alphaengine") -> None:
        self.cache_db = Path(cache_db).expanduser().resolve()
        self.lock_file = resolve_alphaengine_lock_file(self.cache_db)
        self.service_name = service_name
        self._lock_fd: int | None = None

    @property
    def held(self) -> bool:
        return self._lock_fd is not None

    def acquire(self, *, timeout_s: float = 2.0) -> None:
        if self._lock_fd is not None:
            return
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_file), os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        acquired = False
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise AlphaEngineLockBusyError(
                            f"AlphaEngine owner lock busy: {self.lock_file}"
                        ) from None
                    time.sleep(0.05)
            meta = {
                "pid": os.getpid(),
                "service": self.service_name,
                "cache_db": str(self.cache_db),
                "started_at": datetime.now(timezone.utc).isoformat(),
            }
            payload = (json.dumps(meta) + "\n").encode("utf-8")
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, payload)
            os.fsync(fd)
            self._lock_fd = fd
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
        fd = self._lock_fd
        self._lock_fd = None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass


async def run_thread_uninterruptible(
    fn: Callable[..., Any],
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Run ``fn`` in a worker thread and wait until it exits before propagating cancellation.

    Ensures callers holding an async management lock (e.g. ``prepare-handoff`` writing an
    atomic receipt) NEVER release that lock while the underlying thread is still writing to disk.
    """
    task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    cancelled = False
    while True:
        try:
            res = await asyncio.shield(task)
            if cancelled:
                raise asyncio.CancelledError
            return res
        except asyncio.CancelledError:
            cancelled = True
            if task.done():
                if not task.cancelled():
                    task.exception()
                raise
        except Exception:
            if cancelled:
                raise asyncio.CancelledError
            raise


async def drain_and_release_alphaengine_owner_lock(
    *,
    stop_admission: Callable[[], None],
    cancel_pending_tasks: Callable[[], Awaitable[None]],
    mgmt_lock: asyncio.Lock | None,
    active_write_threads_fn: Callable[[], int],
    bg_tasks_fn: Callable[[], int] | None = None,
    release_lock: Callable[[], None],
    poll_interval_s: float = 0.01,
) -> None:
    """Unified AlphaEngine shutdown sequence shared by legacy bridge (:8960) and research host (:8951).

    Order is strictly enforced so a late disk write (SQLite cache, usage ledger publish,
    query log, usage JSONL, or handoff receipt) can NEVER outlive `.alphaengine.owner.lock`
    and overwrite a new owner's state:
      1. Stop admitting new AlphaEngine requests immediately.
      2. Cancel & await pending background search coroutines (avoiding deadlock with an
         in-flight `prepare-handoff` waiting on network-bound search runners).
      3. Acquire `mgmt_lock` so any in-flight `prepare-handoff` / `acquire-lock` (and its
         uninterruptible checkpoint/receipt write threads) finishes completely.
      4. Inside `mgmt_lock`, re-sweep pending tasks and wait until ALL active OS write
         threads (cache, ledger publish, query log, usage JSONL, receipt) reach 0.
      5. Release `.alphaengine.owner.lock`.
    """
    stop_admission()
    await cancel_pending_tasks()

    async def _drain_and_release_under_mgmt_lock() -> None:
        await cancel_pending_tasks()
        while True:
            wt = int(active_write_threads_fn())
            bg = int(bg_tasks_fn()) if bg_tasks_fn is not None else 0
            if wt <= 0 and bg <= 0:
                break
            await asyncio.sleep(poll_interval_s)
        release_lock()

    if mgmt_lock is not None:
        async with mgmt_lock:
            await _drain_and_release_under_mgmt_lock()
    else:
        await _drain_and_release_under_mgmt_lock()


__all__ = [
    "AlphaEngineLockBusyError",
    "AlphaEngineOwnerLock",
    "AlphaEngineStandbyError",
    "DEFAULT_ALPHAENGINE_CACHE_DIR",
    "DEFAULT_ALPHAENGINE_CACHE_FILENAME",
    "DEFAULT_ALPHAENGINE_QUERY_LOG_DIR",
    "DEFAULT_ALPHAENGINE_USAGE_FILE",
    "DEFAULT_BRIDGE_USAGE_FILE",
    "DEFAULT_OWNERSHIP_REL_PATH",
    "OWNER_LEGACY_BRIDGE",
    "OWNER_RESEARCH_HOST",
    "VALID_ALPHAENGINE_OWNERS",
    "active_receipt_write_threads",
    "consume_handoff_receipt_atomic",
    "drain_and_release_alphaengine_owner_lock",
    "inspect_lock_holder",
    "is_handoff_receipt_valid",
    "read_alphaengine_target_owner",
    "read_handoff_receipt",
    "read_ownership_journal",
    "resolve_alphaengine_asset_paths",
    "resolve_alphaengine_cache_db",
    "resolve_alphaengine_lock_file",
    "resolve_alphaengine_receipt_file",
    "resolve_ownership_file",
    "run_thread_uninterruptible",
    "set_alphaengine_target_owner",
    "write_handoff_receipt_atomic",
]
