#!/usr/bin/env python3
"""Standalone host data-task runner daemon (`com.dalton.host-task-daemon`, default `127.0.0.1:8952`).

Batch 5 (§6.6, §7.1 item 5) standalone service that owns execution of host-side
data tasks (`runner: "host"`) and `<data_root>/.dalton-host-runner-state.json`.

Lifecycle & ownership invariants:
1. Exclusive lock BEFORE state manager construction, state read, recovery, or serving:
   - Acquires `<data_root>/.dalton-host-runner.owner.lock` via `HostRunnerOwnerLock`.
   - If another owner process already holds the lock, exits immediately with a clear
     diagnostic message (holder PID, service, lock path) WITHOUT reading the state file,
     constructing `HostTaskManager`, running `recover_host_runner_state_sync()`, or
     binding the HTTP socket.
2. Shared execution & recovery engine:
   - Reuses `scripts/dalton/research_runtime/host_runner` (`HostTaskManager`), the exact
     same implementation inherited by `scripts/dalton/researchdata_bridge.py`.
3. Endpoints:
   - `GET /healthz` (unauthenticated): lock status, active run count & pgids, draining
     state, `ready_to_release_lock`, `max_seen_generation`, and `fence_lost`.
   - `POST /internal/data-tasks/host-run` (admin-token authenticated): identical request
     and response contract to `researchdata_bridge.py` (`503 service_draining` while draining).
   - `POST /internal/data-tasks/host-kill` (admin-token authenticated): identical request
     and response contract to `researchdata_bridge.py`.
   - `POST /internal/data-tasks/drain` (and `GET /internal/data-tasks/drain`, plus
     `/admin/drain` alias; admin-token authenticated): stops accepting new runs, waits
     up to `timeout` seconds for already-started process groups to finish naturally,
     `fsync`s `.dalton-host-runner-state.json`, and reports `ready_to_release_lock: true`
     (or `409 drain_timeout` if runs are still active when timeout elapses).
   - `POST /admin/undrain` (and `/internal/data-tasks/undrain` alias; admin-token
     authenticated): clears the draining flag and resumes accepting new host-run requests.
4. Pure Python 3.11+ standard library (compatible with host venv and system Python).
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hmac
import json
import logging
import os
from pathlib import Path
import signal
import sys
import urllib.parse
from typing import Any
from xml.sax.saxutils import escape as xml_escape

_REPO_ROOT = Path(__file__).resolve().parents[4]
_SCRIPTS_DALTON_DIR = _REPO_ROOT / "scripts" / "dalton"
if str(_SCRIPTS_DALTON_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DALTON_DIR))
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import bridge_subprocess_env  # noqa: E402
from research_runtime.host_runner import (  # noqa: E402
    DEFAULT_HOST_RUNNER_LOCK_TIMEOUT_S,
    HOST_RUNNER_OWNER_LOCK_FILENAME,
    HOST_TASK_GATE_FLAG,
    HOST_TASK_STATE_FILENAME,
    HostRunnerConfig,
    HostRunnerLockBusyError,
    HostRunnerOwnerLock,
    HostTaskManager,
    _run_host_task_gate_cli,
    resolve_host_runner_lock_file,
    resolve_host_runner_lock_timeout_s,
)

SERVICE_LABEL: str = "com.dalton.host-task-daemon"
DEFAULT_DAEMON_HOST: str = "127.0.0.1"
DEFAULT_DAEMON_PORT: int = 8952
DEFAULT_DRAIN_TIMEOUT_S: float = 30.0
MAX_REQUEST_BYTES: int = 256 * 1024
DEFAULT_ENV_FILE_REL = Path(".config/dalton/host-task-daemon.env")
DEFAULT_PLIST_TEMPLATE_REL = Path("scripts/dalton/launchd/com.dalton.host-task-daemon.plist.template")

logger = logging.getLogger("dalton.host_task_daemon")


def _resolve_profile_label() -> str:
    """Resolve active deployment profile via ``src.dalton.profile`` when importable."""
    if "src" in sys.modules and sys.modules["src"] is None:
        return "everflow"
    try:
        from src.dalton.profile import resolve_profile

        return str(resolve_profile().value)
    except Exception:
        return "everflow"


def _read_env_file_dict(path: Path) -> dict[str, str]:
    """Read simple `KEY=VALUE` lines from an env file (matching `researchdata_bridge.py`)."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        raw_lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for raw_line in raw_lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            out[key] = val
    return out


def default_data_tasks_data_root(repo_root: Path | None = None) -> Path:
    root = (repo_root or _REPO_ROOT).expanduser().resolve()
    return (root / "var" / "dalton" / "openclaw-data").resolve()


def default_research_home(home_dir: Path | None = None) -> Path:
    home = (home_dir or Path.home()).expanduser().resolve()
    return (home / "Library" / "Application Support" / "Everflow" / "research").resolve()


@dataclass
class HostTaskDaemonConfig:
    """Runtime configuration for ``com.dalton.host-task-daemon``."""

    host: str = DEFAULT_DAEMON_HOST
    port: int = DEFAULT_DAEMON_PORT
    data_tasks_data_root: Path = default_data_tasks_data_root()
    research_home: Path = default_research_home()
    repo_python: Path = (_REPO_ROOT / ".venv" / "bin" / "python")
    python_bin: str = sys.executable
    admin_token: str = ""
    mcp_token: str = ""
    lock_timeout_s: float = DEFAULT_HOST_RUNNER_LOCK_TIMEOUT_S
    host_task_sigterm_grace_s: float = 5.0
    host_task_mirror_poll_interval_s: float = 15.0
    env_file: Path | None = None

    def to_runner_config(self) -> HostRunnerConfig:
        return HostRunnerConfig(
            data_tasks_data_root=Path(self.data_tasks_data_root).expanduser().resolve(),
            research_home=Path(self.research_home).expanduser().resolve(),
            repo_python=Path(self.repo_python),
            python_bin=str(self.python_bin or sys.executable),
            host_task_sigterm_grace_s=float(self.host_task_sigterm_grace_s),
            host_task_mirror_poll_interval_s=float(self.host_task_mirror_poll_interval_s),
        )

    @classmethod
    def from_env(
        cls,
        *,
        environ: Mapping[str, str] | None = None,
        env_file: Path | str | None = None,
        repo_root: Path | None = None,
        home_dir: Path | None = None,
    ) -> HostTaskDaemonConfig:
        env = dict(os.environ if environ is None else environ)
        eff_repo = (repo_root or _REPO_ROOT).expanduser().resolve()
        eff_home = (home_dir or Path.home()).expanduser().resolve()

        raw_env_file = (
            str(env_file).strip()
            if env_file is not None and str(env_file).strip()
            else str(env.get("DALTON_HOST_TASK_DAEMON_ENV_FILE") or "").strip()
        )
        resolved_env_file = (
            Path(raw_env_file).expanduser()
            if raw_env_file
            else (eff_home / DEFAULT_ENV_FILE_REL)
        )
        file_vals = _read_env_file_dict(resolved_env_file) if resolved_env_file.is_file() else {}

        def _get(key: str, default: str = "") -> str:
            if key in env and str(env.get(key) or "").strip():
                return str(env[key]).strip()
            if key in file_vals and str(file_vals.get(key) or "").strip():
                return str(file_vals[key]).strip()
            return default

        host = _get("DALTON_HOST_TASK_DAEMON_HOST", DEFAULT_DAEMON_HOST) or DEFAULT_DAEMON_HOST
        try:
            port = int(_get("DALTON_HOST_TASK_DAEMON_PORT", str(DEFAULT_DAEMON_PORT)))
        except ValueError:
            port = DEFAULT_DAEMON_PORT

        raw_data_root = _get("DALTON_DATA_TASKS_DATA_ROOT")
        data_root = (
            Path(raw_data_root).expanduser().resolve()
            if raw_data_root
            else default_data_tasks_data_root(eff_repo)
        )

        raw_research_home = _get("DALTON_RESEARCH_HOME")
        research_home = (
            Path(raw_research_home).expanduser().resolve()
            if raw_research_home
            else default_research_home(eff_home)
        )

        raw_repo_py = _get("DALTON_HOST_TASK_REPO_PYTHON")
        repo_python = (
            Path(raw_repo_py).expanduser()
            if raw_repo_py
            else (eff_repo / ".venv" / "bin" / "python")
        )

        admin_token = (
            _get("DALTON_HOST_TASK_ADMIN_TOKEN")
            or _get("DALTON_BRIDGE_ADMIN_TOKEN")
        )
        mcp_token = _get("DALTON_BRIDGE_TOKEN")

        raw_lock_to = _get("DALTON_HOST_RUNNER_LOCK_TIMEOUT_S")
        if raw_lock_to:
            try:
                lock_timeout_s = max(0.0, float(raw_lock_to))
            except ValueError:
                lock_timeout_s = DEFAULT_HOST_RUNNER_LOCK_TIMEOUT_S
        else:
            lock_timeout_s = resolve_host_runner_lock_timeout_s(DEFAULT_HOST_RUNNER_LOCK_TIMEOUT_S)

        try:
            sigterm_grace_s = max(
                0.05,
                float(_get("DALTON_HOST_TASK_SIGTERM_GRACE_S", "5.0") or 5.0),
            )
        except ValueError:
            sigterm_grace_s = 5.0

        try:
            mirror_poll_s = max(
                0.05,
                float(_get("DALTON_HOST_TASK_MIRROR_POLL_INTERVAL_S", "15.0") or 15.0),
            )
        except ValueError:
            mirror_poll_s = 15.0

        return cls(
            host=host,
            port=port,
            data_tasks_data_root=data_root,
            research_home=research_home,
            repo_python=repo_python,
            python_bin=sys.executable,
            admin_token=admin_token,
            mcp_token=mcp_token,
            lock_timeout_s=lock_timeout_s,
            host_task_sigterm_grace_s=sigterm_grace_s,
            host_task_mirror_poll_interval_s=mirror_poll_s,
            env_file=resolved_env_file,
        )


class HostTaskDaemonRuntime:
    """Owns the exclusive ``.dalton-host-runner.owner.lock``, ``HostTaskManager``, and HTTP server."""

    def __init__(
        self,
        config: HostTaskDaemonConfig,
        *,
        manager_factory: Callable[[HostRunnerConfig], HostTaskManager] = HostTaskManager,
        lock_factory: Callable[..., HostRunnerOwnerLock] = HostRunnerOwnerLock,
    ) -> None:
        self.config = config
        self._manager_factory = manager_factory
        self._lock_factory = lock_factory
        self._owner_lock: HostRunnerOwnerLock | None = None
        self._manager: HostTaskManager | None = None
        self._server: asyncio.AbstractServer | None = None
        self._bound_port: int | None = None
        self._started: bool = False
        self._profile_name: str = _resolve_profile_label()
        self._last_recovery: dict[str, Any] | None = None

    @property
    def owner_lock(self) -> HostRunnerOwnerLock | None:
        return self._owner_lock

    @property
    def manager(self) -> HostTaskManager | None:
        return self._manager

    @property
    def bound_port(self) -> int | None:
        return self._bound_port

    @property
    def owner_lock_held(self) -> bool:
        return bool(self._owner_lock is not None and self._owner_lock.is_held)

    @property
    def last_recovery(self) -> dict[str, Any] | None:
        return self._last_recovery

    async def start(self) -> dict[str, Any]:
        """Acquire exclusive owner lock FIRST, then construct ``HostTaskManager`` and recover state.

        Raises :class:`HostRunnerLockBusyError` immediately before constructing the manager,
        reading ``.dalton-host-runner-state.json``, or running ``recover_host_runner_state_sync()``.
        """
        if self._started and self._manager is not None:
            return dict(self._last_recovery or {})

        lock = self._lock_factory(
            self.config.data_tasks_data_root,
            service_name=SERVICE_LABEL,
        )
        # Strict lock-before-construct-and-recover invariant (§6.6, §7.1 item 5):
        lock.acquire(timeout_s=self.config.lock_timeout_s)
        self._owner_lock = lock
        try:
            runner_cfg = self.config.to_runner_config()
            manager = self._manager_factory(runner_cfg)
            self._manager = manager
            recovery = await manager.recover_host_runner_state_on_startup()
            self._last_recovery = dict(recovery)
            self._started = True
            return recovery
        except BaseException:
            self._manager = None
            self._started = False
            self._owner_lock = None
            lock.release()
            raise

    async def start_server(self) -> asyncio.AbstractServer:
        """Start the daemon runtime (acquiring lock + recovering first) and bind HTTP server."""
        if not self._started:
            await self.start()
        if self._server is not None:
            return self._server
        server = await asyncio.start_server(
            lambda r, w: _handle_client(self, r, w),
            host=self.config.host,
            port=self.config.port,
        )
        self._server = server
        sockets = getattr(server, "sockets", None) or ()
        if sockets:
            try:
                self._bound_port = int(sockets[0].getsockname()[1])
            except Exception:
                self._bound_port = int(self.config.port)
        else:
            self._bound_port = int(self.config.port)
        return server

    async def close(self) -> None:
        """Stop HTTP server (if started) and release exclusive owner lock (idempotent)."""
        server = self._server
        self._server = None
        self._bound_port = None
        if server is not None:
            server.close()
            try:
                await server.wait_closed()
            except Exception:
                pass
        lock = self._owner_lock
        self._owner_lock = None
        self._started = False
        if lock is not None:
            lock.release()

    def health_payload(self) -> dict[str, Any]:
        lock_held = self.owner_lock_held
        lock_pid = (
            self._owner_lock.metadata.pid
            if self._owner_lock is not None and self._owner_lock.metadata is not None
            else None
        )
        lock_file = str(resolve_host_runner_lock_file(self.config.data_tasks_data_root))
        mgr = self._manager
        if mgr is not None:
            snap = mgr.drain_status_snapshot()
        else:
            snap = {
                "draining": False,
                "active_runs": 0,
                "active_pgids": [],
                "state_synced": False,
                "ready_to_release_lock": False,
                "ready_for_handoff": False,
                "max_seen_generation": 0,
                "fence_lost": False,
                "state_file": str(
                    Path(self.config.data_tasks_data_root).expanduser().resolve()
                    / HOST_TASK_STATE_FILENAME
                ),
            }
        draining = bool(snap["draining"])
        status = "draining" if draining else ("ok" if lock_held else "stopped")
        return {
            "ok": bool(lock_held and not draining),
            "service": SERVICE_LABEL,
            "status": status,
            "profile": self._profile_name,
            "owner_lock_held": lock_held,
            "owner_lock_file": lock_file,
            "owner_lock_pid": lock_pid,
            "data_root": str(Path(self.config.data_tasks_data_root).expanduser().resolve()),
            **snap,
        }

    def drain_status_payload(self) -> dict[str, Any]:
        lock_held = self.owner_lock_held
        lock_pid = (
            self._owner_lock.metadata.pid
            if self._owner_lock is not None and self._owner_lock.metadata is not None
            else None
        )
        lock_file = str(resolve_host_runner_lock_file(self.config.data_tasks_data_root))
        mgr = self._manager
        if mgr is None:
            return {
                "ok": False,
                "error": "manager_not_initialized",
                "owner_lock_held": lock_held,
                "owner_lock_pid": lock_pid,
                "owner_lock_file": lock_file,
                "draining": False,
                "active_runs": 0,
                "active_pgids": [],
                "ready_to_release_lock": False,
                "ready_for_handoff": False,
                "state_synced": False,
            }
        return {
            "ok": True,
            "owner_lock_held": lock_held,
            "owner_lock_pid": lock_pid,
            "owner_lock_file": lock_file,
            **mgr.drain_status_snapshot(),
        }

    async def handle_drain(self, *, timeout_s: float = DEFAULT_DRAIN_TIMEOUT_S) -> tuple[int, dict[str, Any]]:
        """Stop intake, wait for started runs to finish naturally, fsync state, and report lock-release status."""
        lock_held = self.owner_lock_held
        lock_pid = (
            self._owner_lock.metadata.pid
            if self._owner_lock is not None and self._owner_lock.metadata is not None
            else None
        )
        lock_file = str(resolve_host_runner_lock_file(self.config.data_tasks_data_root))
        mgr = self._manager
        if mgr is None or not lock_held:
            return 503, {
                "ok": False,
                "error": "owner_lock_not_held",
                "owner_lock_held": lock_held,
                "owner_lock_pid": lock_pid,
                "owner_lock_file": lock_file,
                "ready_to_release_lock": False,
                "ready_for_handoff": False,
                "state_synced": False,
            }
        code, payload = await mgr.drain_and_sync(timeout_s=timeout_s)
        enriched = {
            **payload,
            "owner_lock_held": lock_held,
            "owner_lock_pid": lock_pid,
            "owner_lock_file": lock_file,
        }
        return code, enriched

    async def handle_undrain(self) -> tuple[int, dict[str, Any]]:
        """Clear draining flag and resume accepting new host-run requests."""
        lock_held = self.owner_lock_held
        lock_pid = (
            self._owner_lock.metadata.pid
            if self._owner_lock is not None and self._owner_lock.metadata is not None
            else None
        )
        lock_file = str(resolve_host_runner_lock_file(self.config.data_tasks_data_root))
        mgr = self._manager
        if mgr is None or not lock_held:
            return 503, {
                "ok": False,
                "error": "owner_lock_not_held",
                "owner_lock_held": lock_held,
                "owner_lock_pid": lock_pid,
                "owner_lock_file": lock_file,
                "draining": False,
                "ready_to_release_lock": False,
                "ready_for_handoff": False,
                "state_synced": False,
            }
        snap = await mgr.cancel_drain()
        return 200, {
            "ok": True,
            "status": "active",
            "owner_lock_held": lock_held,
            "owner_lock_pid": lock_pid,
            "owner_lock_file": lock_file,
            **snap,
        }


# ----------------------------------------------------------------------
# Minimal stdlib HTTP/1.1 server (matching researchdata_bridge.py semantics)
# ----------------------------------------------------------------------

_STATUS_TEXTS: dict[int, str] = {
    200: "OK",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    409: "Conflict",
    413: "Payload Too Large",
    500: "Internal Server Error",
    503: "Service Unavailable",
}


async def _send_http(
    writer: asyncio.StreamWriter,
    status_code: int,
    status_text: str,
    body_obj: dict[str, Any] | None = None,
) -> None:
    body_bytes = (
        json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
        if body_obj is not None
        else b""
    )
    headers = [
        f"HTTP/1.1 {status_code} {status_text}",
        "Content-Type: application/json; charset=utf-8",
        f"Content-Length: {len(body_bytes)}",
        "Connection: close",
    ]
    header_bytes = ("\r\n".join(headers) + "\r\n\r\n").encode("utf-8")
    writer.write(header_bytes + body_bytes)
    await writer.drain()
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:
        pass


def _extract_supplied_token(headers: Mapping[str, str]) -> str:
    """Extract admin token matching ``researchdata_bridge.py`` (`Authorization: Bearer` or `X-Dalton-Bridge-Token`)."""
    lowered = {k.lower(): v for k, v in headers.items()}
    auth_header = lowered.get("authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    bridge_header = lowered.get("x-dalton-bridge-token", "").strip()
    if bridge_header:
        return bridge_header
    daemon_header = lowered.get("x-dalton-host-task-token", "").strip()
    if daemon_header:
        return daemon_header
    return ""


async def _require_admin_token(
    runtime: HostTaskDaemonRuntime,
    headers: Mapping[str, str],
    writer: asyncio.StreamWriter,
) -> bool:
    """Verify admin management token (fail closed when unset; 403 for non-admin MCP token)."""
    supplied_token = _extract_supplied_token(headers)
    expected_admin = (runtime.config.admin_token or "").strip()
    if not expected_admin or not supplied_token:
        await _send_http(writer, 401, "Unauthorized", {"ok": False, "error": "Unauthorized"})
        return False
    supplied_bytes = supplied_token.encode("utf-8")
    if hmac.compare_digest(supplied_bytes, expected_admin.encode("utf-8")):
        return True
    mcp_token = (runtime.config.mcp_token or "").strip()
    if mcp_token and hmac.compare_digest(supplied_bytes, mcp_token.encode("utf-8")):
        await _send_http(writer, 403, "Forbidden", {"ok": False, "error": "Forbidden"})
        return False
    await _send_http(writer, 401, "Unauthorized", {"ok": False, "error": "Unauthorized"})
    return False


def _parse_drain_timeout(
    body_obj: Mapping[str, Any] | None,
    query_params: Mapping[str, list[str]],
) -> tuple[float | None, str | None]:
    raw: Any = None
    if body_obj is not None:
        if "timeout" in body_obj:
            raw = body_obj.get("timeout")
        elif "timeout_s" in body_obj:
            raw = body_obj.get("timeout_s")
        elif "timeout_seconds" in body_obj:
            raw = body_obj.get("timeout_seconds")
    if raw is None:
        for qk in ("timeout", "timeout_s", "timeout_seconds"):
            vals = query_params.get(qk)
            if vals and vals[0].strip():
                raw = vals[0].strip()
                break
    if raw is None:
        return DEFAULT_DRAIN_TIMEOUT_S, None
    if isinstance(raw, bool):
        return None, "timeout must be a non-negative number"
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None, "timeout must be a non-negative number"
    if val < 0.0:
        return None, "timeout must be a non-negative number"
    return val, None


async def _handle_client(
    runtime: HostTaskDaemonRuntime,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    try:
        req_line_bytes = await asyncio.wait_for(reader.readline(), timeout=15.0)
        if not req_line_bytes:
            writer.close()
            return
        req_line = req_line_bytes.decode("utf-8", errors="replace").strip()
        parts = req_line.split(" ")
        if len(parts) < 2:
            await _send_http(writer, 400, "Bad Request", {"ok": False, "error": "Bad Request"})
            return
        method, raw_target = parts[0].upper(), parts[1]
        parsed_url = urllib.parse.urlsplit(raw_target)
        path = parsed_url.path
        query_params = urllib.parse.parse_qs(parsed_url.query)

        headers: dict[str, str] = {}
        while True:
            hline = await asyncio.wait_for(reader.readline(), timeout=15.0)
            if not hline or hline in (b"\r\n", b"\n"):
                break
            decoded = hline.decode("utf-8", errors="replace").strip()
            if ":" in decoded:
                hk, hv = decoded.split(":", 1)
                headers[hk.strip().lower()] = hv.strip()

        try:
            content_length = int(headers.get("content-length") or "0")
        except ValueError:
            await _send_http(writer, 400, "Bad Request", {"ok": False, "error": "Invalid Content-Length"})
            return
        if content_length < 0 or content_length > MAX_REQUEST_BYTES:
            await _send_http(
                writer,
                413,
                "Payload Too Large",
                {"ok": False, "error": f"Request body exceeds {MAX_REQUEST_BYTES} bytes"},
            )
            return

        body_bytes = b""
        if content_length > 0:
            body_bytes = await asyncio.wait_for(reader.readexactly(content_length), timeout=15.0)

        # Route 1: GET /healthz (unauthenticated)
        if path == "/healthz":
            if method != "GET":
                await _send_http(writer, 405, "Method Not Allowed", {"ok": False, "error": "Method Not Allowed"})
                return
            await _send_http(writer, 200, "OK", runtime.health_payload())
            return

        # All other routes require admin management token
        if not await _require_admin_token(runtime, headers, writer):
            return

        # Route 2: POST /internal/data-tasks/host-run and POST /internal/data-tasks/host-kill
        if path in ("/internal/data-tasks/host-run", "/internal/data-tasks/host-kill"):
            if method != "POST":
                await _send_http(writer, 405, "Method Not Allowed", {"ok": False, "error": "Method Not Allowed"})
                return
            try:
                task_body = json.loads(body_bytes.decode("utf-8"))
                if not isinstance(task_body, dict):
                    raise ValueError("Expected JSON object")
            except Exception:
                await _send_http(writer, 400, "Bad Request", {"ok": False, "error": "Parse error"})
                return
            mgr = runtime.manager
            if mgr is None or not runtime.owner_lock_held:
                await _send_http(
                    writer,
                    503,
                    "Service Unavailable",
                    {"ok": False, "error": "owner_lock_not_held"},
                )
                return
            if path == "/internal/data-tasks/host-run":
                code, payload = await mgr.handle_data_task_host_run(task_body)
            else:
                code, payload = await mgr.handle_data_task_host_kill(task_body)
            await _send_http(writer, code, _STATUS_TEXTS.get(code, "Bad Gateway"), payload)
            return

        # Route 3: POST/GET /internal/data-tasks/drain (and /admin/drain alias)
        if path in ("/internal/data-tasks/drain", "/admin/drain"):
            if method == "GET":
                await _send_http(writer, 200, "OK", runtime.drain_status_payload())
                return
            if method != "POST":
                await _send_http(writer, 405, "Method Not Allowed", {"ok": False, "error": "Method Not Allowed"})
                return
            body_obj: dict[str, Any] = {}
            if body_bytes.strip():
                try:
                    parsed_body = json.loads(body_bytes.decode("utf-8"))
                    if not isinstance(parsed_body, dict):
                        raise ValueError("Expected JSON object")
                    body_obj = parsed_body
                except Exception:
                    await _send_http(writer, 400, "Bad Request", {"ok": False, "error": "Parse error"})
                    return
            timeout_s, err = _parse_drain_timeout(body_obj, query_params)
            if err is not None or timeout_s is None:
                await _send_http(writer, 400, "Bad Request", {"ok": False, "error": err or "invalid timeout"})
                return
            code, payload = await runtime.handle_drain(timeout_s=timeout_s)
            await _send_http(writer, code, _STATUS_TEXTS.get(code, "Bad Gateway"), payload)
            return

        # Route 4: POST /admin/undrain (and /internal/data-tasks/undrain alias)
        if path in ("/admin/undrain", "/internal/data-tasks/undrain"):
            if method != "POST":
                await _send_http(writer, 405, "Method Not Allowed", {"ok": False, "error": "Method Not Allowed"})
                return
            code, payload = await runtime.handle_undrain()
            await _send_http(writer, code, _STATUS_TEXTS.get(code, "Bad Gateway"), payload)
            return

        await _send_http(writer, 404, "Not Found", {"ok": False, "error": "Not Found"})
    except Exception as exc:
        logger.error("Unhandled host_task_daemon error: %s", type(exc).__name__)
        try:
            await _send_http(
                writer,
                500,
                "Internal Server Error",
                {"ok": False, "error": "Internal daemon error"},
            )
        except Exception:
            pass


# ----------------------------------------------------------------------
# LaunchAgent plist rendering (mirrors bridge_subprocess_env.py research-host renderer)
# ----------------------------------------------------------------------


def build_host_task_daemon_plist_xml(
    *,
    template_path: Path,
    repo_root: Path,
    home_dir: Path,
    daemon_env_path: Path | None = None,
    data_root: Path | str | None = None,
    research_home: Path | str | None = None,
    logs_dir: Path | None = None,
    python_bin: Path | str | None = None,
) -> tuple[str, dict[str, str], Path]:
    """Build and validate ``com.dalton.host-task-daemon.plist`` XML with literal absolute paths."""
    bridge_subprocess_env.validate_safe_regular_file_target(template_path, allow_missing=False)

    repo_abs = repo_root.expanduser().resolve()
    home_abs = home_dir.expanduser().resolve()
    daemon_env_abs = (
        bridge_subprocess_env._resolve_abs_without_symlink_deref(daemon_env_path)
        if daemon_env_path is not None
        else (home_abs / DEFAULT_ENV_FILE_REL)
    )
    daemon_vals: dict[str, str] = {}
    if daemon_env_abs.is_file():
        bridge_subprocess_env.validate_safe_regular_file_target(daemon_env_abs, allow_missing=False)
        _, daemon_vals = bridge_subprocess_env.parse_env_file_strict(daemon_env_abs)

    if data_root is not None and str(data_root).strip():
        eff_data_root = str(bridge_subprocess_env._resolve_abs_without_symlink_deref(Path(data_root)))
    elif str(daemon_vals.get("DALTON_DATA_TASKS_DATA_ROOT") or "").strip():
        eff_data_root = str(
            bridge_subprocess_env._resolve_abs_without_symlink_deref(
                Path(daemon_vals["DALTON_DATA_TASKS_DATA_ROOT"])
            )
        )
    else:
        eff_data_root = str(repo_abs / "var" / "dalton" / "openclaw-data")

    if research_home is not None and str(research_home).strip():
        eff_research_home = str(
            bridge_subprocess_env._resolve_abs_without_symlink_deref(Path(research_home))
        )
    elif str(daemon_vals.get("DALTON_RESEARCH_HOME") or "").strip():
        eff_research_home = str(
            bridge_subprocess_env._resolve_abs_without_symlink_deref(
                Path(daemon_vals["DALTON_RESEARCH_HOME"])
            )
        )
    else:
        eff_research_home = str(home_abs / "Library" / "Application Support" / "Everflow" / "research")

    eff_logs = (
        bridge_subprocess_env._resolve_abs_without_symlink_deref(logs_dir)
        if logs_dir is not None
        else (home_abs / "Library" / "Logs")
    )
    if python_bin is not None and str(python_bin).strip():
        eff_python = str(bridge_subprocess_env._resolve_abs_without_symlink_deref(Path(python_bin)))
    else:
        eff_python = str(bridge_subprocess_env._resolve_repo_venv_python(repo_abs))

    tpl = template_path.read_text(encoding="utf-8")
    rendered = (
        tpl.replace("__PYTHON_BIN__", xml_escape(eff_python))
        .replace("__HOST_TASK_DAEMON_ENV_FILE__", xml_escape(str(daemon_env_abs)))
        .replace("__REPO__", xml_escape(str(repo_abs)))
        .replace("__HOME__", xml_escape(str(home_abs)))
        .replace("__DATA_ROOT__", xml_escape(eff_data_root))
        .replace("__RESEARCH_HOME__", xml_escape(eff_research_home))
        .replace("__LOG_DIR__", xml_escape(str(eff_logs)))
    )
    bridge_subprocess_env._validate_rendered_plist(rendered, template_path=template_path)
    meta = {
        "label": SERVICE_LABEL,
        "python_bin": eff_python,
        "env_file": str(daemon_env_abs),
        "data_root": eff_data_root,
        "research_home": eff_research_home,
        "logs_dir": str(eff_logs),
    }
    return rendered, meta, eff_logs


def render_host_task_daemon_plist_atomic(
    *,
    template_path: Path,
    dest_path: Path,
    repo_root: Path,
    home_dir: Path,
    daemon_env_path: Path | None = None,
    data_root: Path | str | None = None,
    research_home: Path | str | None = None,
    logs_dir: Path | None = None,
    python_bin: Path | str | None = None,
    create_logs_dir: bool = False,
) -> dict[str, str]:
    """Render ``com.dalton.host-task-daemon.plist`` atomically (mode ``0644`` + ``fsync``)."""
    bridge_subprocess_env.validate_safe_regular_file_target(dest_path, allow_missing=True)
    rendered, meta, eff_logs = build_host_task_daemon_plist_xml(
        template_path=template_path,
        repo_root=repo_root,
        home_dir=home_dir,
        daemon_env_path=daemon_env_path,
        data_root=data_root,
        research_home=research_home,
        logs_dir=logs_dir,
        python_bin=python_bin,
    )
    if create_logs_dir:
        bridge_subprocess_env.validate_safe_directory_target(eff_logs)
        eff_logs.mkdir(parents=True, exist_ok=True)
        bridge_subprocess_env.validate_safe_directory_target(eff_logs)
    bridge_subprocess_env.atomic_write_text(dest_path, rendered, mode=0o644)
    return {
        "dest": str(dest_path),
        **meta,
    }


# ----------------------------------------------------------------------
# CLI entrypoint
# ----------------------------------------------------------------------


async def run_daemon(config: HostTaskDaemonConfig) -> int:
    """Acquire lock, recover state, and serve HTTP until SIGTERM/SIGINT."""
    runtime = HostTaskDaemonRuntime(config)
    try:
        recovery = await runtime.start()
    except HostRunnerLockBusyError as exc:
        logger.error("Cannot start %s: %s", SERVICE_LABEL, exc)
        print(f"ERROR: Cannot start {SERVICE_LABEL}: {exc}", file=sys.stderr, flush=True)
        return 1

    if not config.admin_token:
        logger.warning(
            "DALTON_HOST_TASK_ADMIN_TOKEN / DALTON_BRIDGE_ADMIN_TOKEN is not set; "
            "all admin endpoints will fail closed with 401 Unauthorized"
        )

    server = await runtime.start_server()
    logger.info(
        "%s listening on http://%s:%d (data_root=%s, lock=%s, max_seen_generation=%s, fence_lost=%s)",
        SERVICE_LABEL,
        config.host,
        runtime.bound_port or config.port,
        config.data_tasks_data_root,
        resolve_host_runner_lock_file(config.data_tasks_data_root),
        recovery.get("max_seen_generation"),
        recovery.get("fence_lost"),
    )

    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    installed_signals: list[signal.Signals] = []
    if main_task is not None:
        def _cancel_on_signal() -> None:
            if not main_task.done():
                main_task.cancel()

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, _cancel_on_signal)
                installed_signals.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
    try:
        async with server:
            await server.serve_forever()
    except asyncio.CancelledError:
        pass
    finally:
        for sig in installed_signals:
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        await runtime.close()
    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dalton standalone host data-task daemon (com.dalton.host-task-daemon)",
    )
    parser.add_argument("--host", default=None, help="Bind host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default 8952)")
    parser.add_argument("--data-root", default=None, help="Path to openclaw-data root directory")
    parser.add_argument("--research-home", default=None, help="Path to DALTON_RESEARCH_HOME")
    parser.add_argument("--env-file", default=None, help="Path to daemon env file")
    parser.add_argument(
        "--lock-timeout",
        type=float,
        default=None,
        help="Seconds to wait for .dalton-host-runner.owner.lock before failing (default 0.0)",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Offline config self-test (no lock, no state read, no network)",
    )
    parser.add_argument(
        "--render-plist",
        default=None,
        help="Render LaunchAgent plist atomically to destination path and exit (does not install)",
    )
    parser.add_argument("--template", default=None, help="Optional LaunchAgent plist template path")
    parser.add_argument("--repo-root", default=None, help="Optional repo root for plist rendering")
    parser.add_argument("--home-dir", default=None, help="Optional home directory for plist rendering")
    parser.add_argument("--logs-dir", default=None, help="Optional logs directory for plist rendering")
    parser.add_argument("--python-bin", default=None, help="Optional Python binary path for plist rendering")
    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = sys.argv if argv is None else argv
    if HOST_TASK_GATE_FLAG in raw_argv:
        return _run_host_task_gate_cli(list(raw_argv))

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    parser = _build_arg_parser()
    args = parser.parse_args(list(raw_argv[1:]))

    if args.render_plist:
        repo_root = Path(args.repo_root).expanduser().resolve() if args.repo_root else _REPO_ROOT
        home_dir = Path(args.home_dir).expanduser().resolve() if args.home_dir else Path.home()
        template_path = (
            Path(args.template).expanduser().resolve()
            if args.template
            else (repo_root / DEFAULT_PLIST_TEMPLATE_REL)
        )
        result = render_host_task_daemon_plist_atomic(
            template_path=template_path,
            dest_path=Path(args.render_plist),
            repo_root=repo_root,
            home_dir=home_dir,
            daemon_env_path=Path(args.env_file) if args.env_file else None,
            data_root=args.data_root,
            research_home=args.research_home,
            logs_dir=Path(args.logs_dir) if args.logs_dir else None,
            python_bin=args.python_bin,
        )
        print(json.dumps({"ok": True, **result}, ensure_ascii=False))
        return 0

    config = HostTaskDaemonConfig.from_env(env_file=args.env_file)
    if args.host is not None:
        config.host = str(args.host).strip() or DEFAULT_DAEMON_HOST
    if args.port is not None:
        config.port = int(args.port)
    if args.data_root is not None:
        config.data_tasks_data_root = Path(args.data_root).expanduser().resolve()
    if args.research_home is not None:
        config.research_home = Path(args.research_home).expanduser().resolve()
    if args.lock_timeout is not None:
        config.lock_timeout_s = max(0.0, float(args.lock_timeout))

    if args.self_test:
        print(
            f"{SERVICE_LABEL} self-test ok "
            f"(host={config.host}, port={config.port}, data_root={config.data_tasks_data_root}, "
            f"lock_file={HOST_RUNNER_OWNER_LOCK_FILENAME})"
        )
        return 0

    try:
        return asyncio.run(run_daemon(config))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
