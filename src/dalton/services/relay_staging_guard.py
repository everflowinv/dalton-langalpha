"""Coordination guards for ``.wsfiles-relay-*`` restore staging files.

Prevents two production failure modes where relayed staging files vanish before
placement:
1. Ambient ``ProjectContext`` folding ``aupload_file_bytes`` paths into another
   workspace's folder when restore runs inside an active turn context.
2. Concurrent orphan sweeps (``pull_direct(..., sweep_orphans=True)``) unlinking
   unlocked ``.wsfiles-relay-*`` files uploaded by an in-flight ``_restore_relay``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from ptc_agent.core import project_context as _project_context
from ptc_agent.core.sandbox.retry import RetryPolicy

logger = logging.getLogger(__name__)

# Matches ``wsfiles_transfer_runtime._SWEEP_LOCK_NAME`` so cross-process staging
# writes share the exact same flock file as orphan sweeps.
SWEEP_LOCK_NAME = ".wsfiles-sweep.lock"


@dataclass
class _LockEntry:
    lock: asyncio.Lock
    waiters: int = 0


_TRANSFER_LOCKS: dict[tuple[str | int, str], _LockEntry] = {}
_HELD_TRANSFER_KEYS: ContextVar[frozenset[tuple[str | int, str]]] = ContextVar(
    "dalton_relay_transfer_lock_keys", default=frozenset()
)


def _transfer_key(sandbox: Any, workspace_root: str) -> tuple[str | int, str]:
    sandbox_id = getattr(sandbox, "sandbox_id", None)
    sb_key: str | int = (
        sandbox_id if isinstance(sandbox_id, str) and sandbox_id else id(sandbox)
    )
    return (sb_key, os.path.normpath(workspace_root))


@contextmanager
def without_ambient_project() -> Iterator[None]:
    """Temporarily clear ``current_project()`` so explicit layout paths do not fold."""
    token = _project_context._current.set(None)
    try:
        yield
    finally:
        _project_context._current.reset(token)


@asynccontextmanager
async def relay_transfer_lock(sandbox: Any, workspace_root: str) -> AsyncIterator[None]:
    """Serialize relay staging/placement with sweeping pulls on the same root.

    Re-entrant within the same asyncio task so ``_restore_relay`` can hold the
    lock across both staging uploads and its own ``pull_direct`` call without
    deadlocking while concurrent tasks' sweeping ``pull_direct`` calls wait.
    """
    key = _transfer_key(sandbox, workspace_root)
    held = _HELD_TRANSFER_KEYS.get()
    if key in held:
        yield
        return

    entry = _TRANSFER_LOCKS.get(key)
    if entry is None:
        entry = _LockEntry(lock=asyncio.Lock())
        _TRANSFER_LOCKS[key] = entry
    entry.waiters += 1
    try:
        await entry.lock.acquire()
    except BaseException:
        entry.waiters -= 1
        if entry.waiters == 0 and not entry.lock.locked() and _TRANSFER_LOCKS.get(key) is entry:
            _TRANSFER_LOCKS.pop(key, None)
        raise

    token = _HELD_TRANSFER_KEYS.set(held | {key})
    try:
        yield
    finally:
        _HELD_TRANSFER_KEYS.reset(token)
        entry.waiters -= 1
        entry.lock.release()
        if entry.waiters == 0 and not entry.lock.locked() and _TRANSFER_LOCKS.get(key) is entry:
            _TRANSFER_LOCKS.pop(key, None)


def _guard_cmd_succeeded(res: Any) -> bool:
    if res is False:
        return False
    if isinstance(res, dict):
        if res.get("success") is False:
            return False
        if res.get("exit_code") not in (None, 0):
            return False
        if res.get("returncode") not in (None, 0):
            return False
        return True
    exit_code = getattr(res, "exit_code", None)
    if exit_code is not None:
        return exit_code == 0
    return True


async def _exec_guard_command(
    sandbox: Any,
    cmd: str,
    *,
    timeout: int = 30,
) -> Any:
    runtime = getattr(sandbox, "runtime", None)
    runtime_call = getattr(sandbox, "_runtime_call", None)
    if callable(runtime_call) and runtime is not None and hasattr(runtime, "exec"):
        return await runtime_call(
            runtime.exec,
            cmd,
            timeout=timeout,
            retry_policy=RetryPolicy.SAFE,
        )
    return await sandbox.execute_bash_command(cmd)


def _build_acquire_sweep_lock_cmd(
    workspace_root: str,
    lease_path: str,
    ttl_s: int,
) -> str:
    child_code = (
        "import os, sys, time\n"
        "try:\n"
        "    import fcntl\n"
        "except ImportError:\n"
        "    fcntl = None\n"
        "lock_p, lease_p, wfd, ttl = sys.argv[1], sys.argv[2], int(sys.argv[3]), float(sys.argv[4])\n"
        "lfd = None\n"
        "sfd = None\n"
        "try:\n"
        "    lfd = os.open(lease_p, os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0))\n"
        "    if fcntl is not None:\n"
        "        fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "    os.ftruncate(lfd, 0)\n"
        "    os.write(lfd, f'{os.getpid()}\\n'.encode('ascii'))\n"
        "    if fcntl is not None:\n"
        "        sfd = os.open(lock_p, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)\n"
        "        fcntl.flock(sfd, fcntl.LOCK_SH)\n"
        "    st_lfd = os.fstat(lfd)\n"
        "    st_lp = os.lstat(lease_p)\n"
        "    if (st_lfd.st_dev, st_lfd.st_ino) != (st_lp.st_dev, st_lp.st_ino):\n"
        "        sys.exit(1)\n"
        "    os.write(wfd, b'OK')\n"
        "    os.close(wfd)\n"
        "    wfd = -1\n"
        "    deadline = time.monotonic() + ttl\n"
        "    while time.monotonic() < deadline:\n"
        "        try:\n"
        "            st_now = os.lstat(lease_p)\n"
        "        except OSError:\n"
        "            break\n"
        "        if (st_now.st_dev, st_now.st_ino) != (st_lfd.st_dev, st_lfd.st_ino):\n"
        "            break\n"
        "        time.sleep(0.05)\n"
        "finally:\n"
        "    if wfd >= 0:\n"
        "        try: os.close(wfd)\n"
        "        except OSError: pass\n"
        "    if sfd is not None:\n"
        "        try: os.close(sfd)\n"
        "        except OSError: pass\n"
        "    if lfd is not None:\n"
        "        try: os.close(lfd)\n"
        "        except OSError: pass\n"
        "    try: os.unlink(lease_p)\n"
        "    except OSError: pass\n"
    )
    parent_code = (
        "import os, subprocess, sys\n"
        "root, lease_p, lock_name, ttl_s, child_code = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]\n"
        "os.makedirs(root, exist_ok=True)\n"
        "lock_p = os.path.join(root, lock_name)\n"
        "fd = os.open(lease_p, os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)\n"
        "os.close(fd)\n"
        "rfd, wfd = os.pipe()\n"
        "try:\n"
        "    subprocess.Popen(\n"
        "        [sys.executable, '-c', child_code, lock_p, lease_p, str(wfd), ttl_s],\n"
        "        stdin=subprocess.DEVNULL,\n"
        "        stdout=subprocess.DEVNULL,\n"
        "        stderr=subprocess.DEVNULL,\n"
        "        close_fds=True,\n"
        "        pass_fds=(wfd,),\n"
        "        start_new_session=True,\n"
        "    )\n"
        "except BaseException:\n"
        "    os.close(rfd); os.close(wfd)\n"
        "    try: os.unlink(lease_p)\n"
        "    except OSError: pass\n"
        "    raise\n"
        "os.close(wfd)\n"
        "try:\n"
        "    ack = os.read(rfd, 2)\n"
        "finally:\n"
        "    os.close(rfd)\n"
        "if ack != b'OK':\n"
        "    try: os.unlink(lease_p)\n"
        "    except OSError: pass\n"
        "    sys.exit(1)\n"
    )
    return (
        f"python3 -c {shlex.quote(parent_code)} "
        f"{shlex.quote(workspace_root)} {shlex.quote(lease_path)} "
        f"{shlex.quote(SWEEP_LOCK_NAME)} {int(max(10, ttl_s))} {shlex.quote(child_code)}"
    )


def _build_release_sweep_lock_cmd(lease_path: str) -> str:
    body = (
        "import errno, os, signal, sys, time\n"
        "try:\n"
        "    import fcntl\n"
        "except ImportError:\n"
        "    fcntl = None\n"
        "lease_p = sys.argv[1]\n"
        "try:\n"
        "    lfd = os.open(lease_p, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))\n"
        "except OSError:\n"
        "    sys.exit(0)\n"
        "try:\n"
        "    alive = False\n"
        "    if fcntl is not None:\n"
        "        try:\n"
        "            fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "        except OSError as exc:\n"
        "            if exc.errno in (errno.EACCES, errno.EAGAIN):\n"
        "                alive = True\n"
        "    pid = None\n"
        "    if alive:\n"
        "        try:\n"
        "            raw = os.read(lfd, 32).decode('ascii', errors='ignore').strip()\n"
        "            pid = int(raw) if raw else None\n"
        "        except (OSError, ValueError):\n"
        "            pid = None\n"
        "    try:\n"
        "        os.unlink(lease_p)\n"
        "    except OSError:\n"
        "        pass\n"
        "    if alive and pid and pid > 1:\n"
        "        try:\n"
        "            os.kill(pid, signal.SIGTERM)\n"
        "        except OSError:\n"
        "            pass\n"
        "        if fcntl is not None:\n"
        "            deadline = time.monotonic() + 2.0\n"
        "            while time.monotonic() < deadline:\n"
        "                try:\n"
        "                    fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "                    break\n"
        "                except OSError:\n"
        "                    time.sleep(0.01)\n"
        "finally:\n"
        "    try:\n"
        "        os.close(lfd)\n"
        "    except OSError:\n"
        "        pass\n"
    )
    return f"python3 -c {shlex.quote(body)} {shlex.quote(lease_path)}"


@asynccontextmanager
async def sandbox_staging_sweep_lock(
    sandbox: Any,
    workspace_root: str,
    *,
    ttl_s: int = 300,
) -> AsyncIterator[None]:
    """Hold a shared flock on ``.wsfiles-sweep.lock`` inside the sandbox during staging.

    Reuses the exact ``.wsfiles-sweep.lock`` ``fcntl.flock`` convention enforced by
    ``wsfiles_transfer_runtime._sweep_orphan_staging`` (which acquires ``LOCK_EX``),
    so an orphan sweep triggered by another backend worker waits instead of deleting
    in-flight ``.wsfiles-relay-*`` staging or part files.
    """
    root = workspace_root.rstrip("/")
    # ``.wsfiles-tlock-*`` is excluded from backups and skipped by orphan sweeps.
    lease_path = f"{root}/.wsfiles-tlock-relay-{uuid.uuid4().hex[:16]}"
    acquire_cmd = _build_acquire_sweep_lock_cmd(root, lease_path, ttl_s)
    release_cmd = _build_release_sweep_lock_cmd(lease_path)
    try:
        res = await _exec_guard_command(
            sandbox,
            acquire_cmd,
            timeout=max(30, min(int(ttl_s), 120)),
        )
        if not _guard_cmd_succeeded(res):
            raise RuntimeError(
                f"Failed to acquire sandbox sweep lock in {workspace_root}"
            )
        yield
    finally:
        try:
            await asyncio.shield(
                _exec_guard_command(sandbox, release_cmd, timeout=15)
            )
        except Exception as exc:
            logger.warning(
                "Failed to release sandbox sweep lock (%s): %s",
                lease_path,
                exc,
            )
