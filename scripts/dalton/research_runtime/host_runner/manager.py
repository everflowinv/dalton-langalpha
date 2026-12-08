"""Shared host data-task state manager and mixin extracted from ``scripts/dalton/researchdata_bridge.py``.

Both ``ResearchDataBridge`` (via :class:`HostRunnerMixin`) and the standalone
``scripts/dalton/ops/prod/host_task_daemon.py`` (via :class:`HostTaskManager`) execute
this exact state-file persistence, startup recovery, ``fence_lost`` protection,
``host-run``, and ``host-kill`` implementation.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import sys
import time
from typing import Any
import uuid

from .helpers import (
    BBG_HOST_JOB_KEYS,
    HOST_TASK_FENCE_LOST_FILENAME,
    HOST_TASK_GATE_FLAG,
    HOST_TASK_STATE_FILENAME,
    HostCommandRejected,
    _HostTaskVaultRedactor,
    _cleanup_stale_host_outbox_staging_dirs,
    _create_host_outbox_staging_dir,
    _finalize_host_run_outbox_file,
    _fsync_dir,
    _get_process_leader_lstart_sync,
    _list_host_processes_ps,
    _normalize_lstart,
    _normalize_ps_rows,
    _reap_pgid_zombies,
    _resolve_host_task_env_from_manifest,
    _scan_and_stop_fence_lost_pgids_sync,
    _stop_and_verify_host_pgids_sync,
    _stream_and_wait_host_proc,
    bridge_subprocess_env,
    resolve_host_run_command_spec,
)

logger = logging.getLogger("dalton.host_runner")


@dataclass
class HostRunnerConfig:
    """Minimal configuration required by :class:`HostTaskManager`."""

    data_tasks_data_root: Path
    research_home: Path
    repo_python: Path
    python_bin: str = sys.executable
    host_task_sigterm_grace_s: float = 5.0
    host_task_mirror_poll_interval_s: float = 15.0


class HostRunnerMixin:
    """Mixin implementing host data-task state management, recovery, ``host-run``, and ``host-kill``."""

    cfg: Any

    def _init_host_runner_state(self) -> None:
        """Initialize host data-task runner state attributes and asyncio lock."""
        self._host_runner_lock = asyncio.Lock()
        self._host_max_seen_generation: int = 0
        self._host_active_runs: dict[int, dict[str, Any]] = {}
        self._host_running_procs: dict[int, Any] = {}
        self._host_killed_pgids: set[int] = set()
        self._host_fence_lost: bool = False
        self._host_ps_list_fn: Any = None
        self._host_task_command_override: list[str] | None = None
        self._host_abort_before_gate_release: bool = False
        self._host_runner_draining: bool = False
        self._host_inflight_runs: int = 0
        self._host_state_synced_after_drain: bool = False
        self._host_drain_epoch: int = 0

    def _get_ps_list_fn(self) -> Any:
        """Return configured process-table reader (`_list_host_processes_ps` unless injected in tests)."""
        return self._host_ps_list_fn or _list_host_processes_ps

    def _host_gate_script_path(self) -> Path:
        """Return the Python script invoked with ``--dalton-host-task-gate``."""
        return Path(__file__).resolve().with_name("helpers.py")

    def _cleanup_stale_host_outbox_staging_dirs_hook(self) -> int:
        """Cleanup hook overridable by legacy bridge to preserve module-level monkeypatch compatibility."""
        return _cleanup_stale_host_outbox_staging_dirs()

    def _is_host_runner_draining(self) -> bool:
        """Return True while the host runner is draining and rejecting new ``host-run`` requests."""
        return bool(getattr(self, "_host_runner_draining", False))

    def _can_write_host_runner_state_file(self) -> bool:
        """Return True iff this runner currently owns state-file writes (overridden by legacy bridge)."""
        return True

    def _host_runner_state_file(self) -> Path:
        """Return `<data_root>/.dalton-host-runner-state.json`."""
        return Path(self.cfg.data_tasks_data_root).resolve() / HOST_TASK_STATE_FILENAME

    def _host_runner_fence_lost_file(self) -> Path:
        """Return `<data_root>/.dalton-host-runner-fence-lost`."""
        return Path(self.cfg.data_tasks_data_root).resolve() / HOST_TASK_FENCE_LOST_FILENAME

    def _has_fence_lost_marker_file_sync(self) -> bool:
        """Return True when `<data_root>/.dalton-host-runner-fence-lost` exists."""
        return self._host_runner_fence_lost_file().exists()

    def _write_fence_lost_marker_file_sync(self, *, reason: str = "corrupt_state_file") -> None:
        """Atomically create `<data_root>/.dalton-host-runner-fence-lost` with mode `0600`, recording timestamp and reason."""
        marker_file = self._host_runner_fence_lost_file()
        marker_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "reason": str(reason),
        }
        encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        tmp_path = marker_file.with_name(
            f".{marker_file.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        )
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            os.write(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, marker_file)
        os.chmod(marker_file, 0o600)
        _fsync_dir(marker_file.parent)

    def _remove_fence_lost_marker_file_sync(self) -> None:
        """Remove `<data_root>/.dalton-host-runner-fence-lost` if present."""
        marker_file = self._host_runner_fence_lost_file()
        try:
            marker_file.unlink()
        except FileNotFoundError:
            pass

    def _write_host_runner_state_file_sync(
        self,
        *,
        max_seen_generation: int | None = None,
        active_runs: dict[int, dict[str, Any]] | None = None,
        fence_lost: bool | None = None,
    ) -> bool:
        """Atomically persist `fence_lost`, `max_seen_generation`, and active process groups (`pgid` + leader `lstart`) with mode `0600`."""
        if fence_lost is not None:
            self._host_fence_lost = bool(fence_lost)
        if max_seen_generation is not None:
            self._host_max_seen_generation = int(max_seen_generation)
        if active_runs is not None:
            self._host_active_runs = {int(k): dict(v) for k, v in active_runs.items()}
        state_file = self._host_runner_state_file()
        state_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "fence_lost": bool(self._host_fence_lost),
            "max_seen_generation": 0 if self._host_fence_lost else int(self._host_max_seen_generation),
            "pgids": sorted(int(k) for k in self._host_active_runs.keys()),
            "active_runs": [
                dict(self._host_active_runs[k]) for k in sorted(self._host_active_runs.keys())
            ],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        tmp_path = state_file.with_name(
            f".{state_file.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        )
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            os.write(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, state_file)
        os.chmod(state_file, 0o600)
        _fsync_dir(state_file.parent)
        return True

    def _read_host_runner_state_file_sync(
        self,
    ) -> tuple[int, dict[int, dict[str, Any]], bool, bool]:
        """Read and validate `.dalton-host-runner-state.json`.

        Returns `(max_seen_generation, active_runs_by_pgid, is_corrupt, fence_lost)`.
        When the file does not exist, returns `(0, {}, False, False)`.
        When JSON parsing fails or any field has an invalid type/missing leader `lstart`,
        returns `(0, {}, True, False)`.
        """
        state_file = self._host_runner_state_file()
        if not state_file.exists():
            return 0, {}, False, False
        if not state_file.is_file():
            return 0, {}, True, False
        try:
            raw = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Host runner state file is corrupt (invalid JSON): %s", type(exc).__name__)
            return 0, {}, True, False
        if not isinstance(raw, dict):
            logger.warning("Host runner state file is corrupt (root is not object)")
            return 0, {}, True, False
        raw_fence_lost = raw.get("fence_lost", False)
        if not isinstance(raw_fence_lost, bool):
            logger.warning("Host runner state file is corrupt (invalid fence_lost)")
            return 0, {}, True, False
        if "max_seen_generation" not in raw:
            logger.warning("Host runner state file is corrupt (missing max_seen_generation)")
            return 0, {}, True, False
        raw_gen = raw.get("max_seen_generation")
        if isinstance(raw_gen, bool) or not isinstance(raw_gen, int) or raw_gen < 0:
            logger.warning("Host runner state file is corrupt (invalid max_seen_generation)")
            return 0, {}, True, False

        if "active_runs" not in raw and "pgids" not in raw:
            logger.warning("Host runner state file is corrupt (missing active_runs/pgids)")
            return 0, {}, True, False

        allow_null_lstart = bool(raw_fence_lost) or self._has_fence_lost_marker_file_sync()
        active: dict[int, dict[str, Any]] = {}
        if "active_runs" in raw:
            raw_runs = raw.get("active_runs")
            if not isinstance(raw_runs, list):
                logger.warning("Host runner state file is corrupt (active_runs is not list)")
                return 0, {}, True, False
            for item in raw_runs:
                if not isinstance(item, dict):
                    logger.warning("Host runner state file is corrupt (active_runs entry is not dict)")
                    return 0, {}, True, False
                pgid_val = item.get("pgid")
                lstart_val = item.get("lstart")
                if isinstance(pgid_val, bool) or not isinstance(pgid_val, int) or pgid_val <= 0:
                    logger.warning("Host runner state file is corrupt (invalid pgid in active_runs)")
                    return 0, {}, True, False
                if allow_null_lstart and lstart_val is None:
                    norm_lstart: str | None = None
                elif isinstance(lstart_val, str) and _normalize_lstart(lstart_val):
                    norm_lstart = _normalize_lstart(lstart_val)
                else:
                    logger.warning("Host runner state file is corrupt (missing/invalid lstart in active_runs)")
                    return 0, {}, True, False
                entry_copy = dict(item)
                entry_copy["pgid"] = int(pgid_val)
                entry_copy["lstart"] = norm_lstart
                active[int(pgid_val)] = entry_copy

        if "pgids" in raw:
            raw_pgids = raw.get("pgids")
            if not isinstance(raw_pgids, list):
                logger.warning("Host runner state file is corrupt (pgids is not list)")
                return 0, {}, True, False
            for p in raw_pgids:
                if isinstance(p, bool) or not isinstance(p, int) or p <= 0:
                    logger.warning("Host runner state file is corrupt (invalid entry in pgids)")
                    return 0, {}, True, False
                if int(p) not in active:
                    logger.warning("Host runner state file is corrupt (pgid %s missing active_runs lstart)", p)
                    return 0, {}, True, False

        return int(raw_gen), active, False, bool(raw_fence_lost)

    def _archive_corrupt_host_runner_state_file_sync(self) -> bool:
        """Archive corrupt `.dalton-host-runner-state.json` only when state-file writes are owned."""
        if not self._can_write_host_runner_state_file():
            logger.warning(
                "Skipping corrupt host runner state file archive after ownership handoff/lock release"
            )
            return False
        state_file = self._host_runner_state_file()
        if not state_file.exists():
            return False
        utc_tag = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        archive_path = state_file.with_name(f"{state_file.name}.corrupt-{utc_tag}")
        suffix = 1
        while archive_path.exists():
            archive_path = state_file.with_name(f"{state_file.name}.corrupt-{utc_tag}-{suffix}")
            suffix += 1
        try:
            os.replace(state_file, archive_path)
            logger.warning("Archived corrupt host runner state file to %s", archive_path)
            return True
        except OSError as exc:
            logger.warning("Failed archiving corrupt host runner state file: %s", type(exc).__name__)
            return False

    def _enter_fence_lost_on_corrupt_state_sync(self) -> tuple[list[int], list[int], bool]:
        """Atomically create `.dalton-host-runner-fence-lost` (0600) first; only on success archive corrupt state file, write new state file, and scan/stop Dalton task groups."""
        self._host_fence_lost = True
        self._host_max_seen_generation = 0
        try:
            self._write_fence_lost_marker_file_sync(reason="corrupt_state_file")
        except Exception as exc:
            logger.error(
                "Failed writing host runner fence_lost marker file %s: %s",
                self._host_runner_fence_lost_file(),
                type(exc).__name__,
            )
            return [], sorted(self._host_active_runs.keys()), False

        self._archive_corrupt_host_runner_state_file_sync()

        try:
            self._write_host_runner_state_file_sync()
        except Exception as exc:
            logger.warning("Failed writing initial fence_lost state file: %s", type(exc).__name__)

        data_root = Path(self.cfg.data_tasks_data_root).resolve()
        stopped, remaining, remaining_active, scan_confirmed = _scan_and_stop_fence_lost_pgids_sync(
            data_root,
            active_runs=self._host_active_runs,
            sigterm_grace_s=self.cfg.host_task_sigterm_grace_s,
            ps_list_fn=self._get_ps_list_fn(),
        )
        self._host_active_runs = remaining_active
        for pgid in stopped:
            self._host_running_procs.pop(pgid, None)
        try:
            self._write_host_runner_state_file_sync()
        except Exception as exc:
            logger.warning("Failed persisting fence_lost state file: %s", type(exc).__name__)
        return stopped, remaining, scan_confirmed

    def recover_host_runner_state_sync(self) -> dict[str, Any]:
        """Synchronously check `.dalton-host-runner-fence-lost` and state file, restore `max_seen_generation`, and stop/verify recorded `pgid`s."""
        self._cleanup_stale_host_outbox_staging_dirs_hook()  # DALTON-HOOK(host-job-secrets)
        marker_exists = self._has_fence_lost_marker_file_sync()
        loaded_gen, loaded_active, is_corrupt, _file_fence_lost = self._read_host_runner_state_file_sync()
        if is_corrupt:
            stopped_corrupt, remaining_corrupt, _ = self._enter_fence_lost_on_corrupt_state_sync()
            return {
                "max_seen_generation": 0,
                "stopped_pgids": stopped_corrupt,
                "remaining_pgids": remaining_corrupt,
                "confirmed": False,
                "fence_lost": True,
            }

        if marker_exists or self._host_fence_lost:
            self._host_fence_lost = True
            self._host_max_seen_generation = 0
            for pgid, info in loaded_active.items():
                self._host_active_runs.setdefault(pgid, info)
            data_root = Path(self.cfg.data_tasks_data_root).resolve()
            stopped_fl, remaining_fl, remaining_active_fl, _ = _scan_and_stop_fence_lost_pgids_sync(
                data_root,
                active_runs=self._host_active_runs,
                sigterm_grace_s=self.cfg.host_task_sigterm_grace_s,
                ps_list_fn=self._get_ps_list_fn(),
            )
            self._host_active_runs = remaining_active_fl
            for pgid in stopped_fl:
                self._host_running_procs.pop(pgid, None)
            if marker_exists:
                try:
                    self._write_host_runner_state_file_sync()
                except Exception as exc:
                    logger.warning("Failed writing fence_lost state on startup recovery: %s", type(exc).__name__)
            return {
                "max_seen_generation": 0,
                "stopped_pgids": stopped_fl,
                "remaining_pgids": remaining_fl,
                "confirmed": False,
                "fence_lost": True,
            }

        if loaded_gen > self._host_max_seen_generation:
            self._host_max_seen_generation = loaded_gen
        for pgid, info in loaded_active.items():
            self._host_active_runs.setdefault(pgid, info)

        stopped_pgids: list[int] = []
        remaining_pgids: list[int] = []
        if self._host_active_runs:
            stopped_pgids, remaining_pgids = _stop_and_verify_host_pgids_sync(
                self._host_active_runs,
                data_root=Path(self.cfg.data_tasks_data_root).resolve(),
                sigterm_grace_s=self.cfg.host_task_sigterm_grace_s,
                ps_list_fn=self._get_ps_list_fn(),
            )
            for pgid in stopped_pgids:
                self._host_active_runs.pop(pgid, None)
                self._host_running_procs.pop(pgid, None)

        if (
            self._host_runner_state_file().is_file()
            or self._host_max_seen_generation > 0
            or self._host_active_runs
        ):
            try:
                self._write_host_runner_state_file_sync()
            except Exception as exc:
                logger.warning("Failed writing host runner state on startup recovery: %s", type(exc).__name__)

        return {
            "max_seen_generation": self._host_max_seen_generation,
            "stopped_pgids": stopped_pgids,
            "remaining_pgids": remaining_pgids,
            "confirmed": len(remaining_pgids) == 0 and not self._host_fence_lost,
            "fence_lost": self._host_fence_lost,
        }

    async def recover_host_runner_state_on_startup(self) -> dict[str, Any]:
        """Restore `max_seen_generation` and stop/verify recorded host task process groups before serving."""
        async with self._host_runner_lock:
            return await asyncio.to_thread(self.recover_host_runner_state_sync)

    async def handle_data_task_host_kill(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Handle `POST /internal/data-tasks/host-kill` (§2.3 item 3).

        Raises `max_seen_generation` monotonically, stops all recorded data-task process
        groups (`SIGTERM` -> 5s -> `SIGKILL`), and only removes records /
        confirms once all target process groups are verified exited via `ps -ww -x -o pid=,pgid=,lstart=,command=`.
        """
        raw_gen = body.get("generation")
        if raw_gen is not None and (isinstance(raw_gen, bool) or not isinstance(raw_gen, int) or raw_gen < 0):
            return 400, {"ok": False, "confirmed": False, "error": "generation must be a non-negative integer"}

        async with self._host_runner_lock:
            marker_exists = await asyncio.to_thread(self._has_fence_lost_marker_file_sync)
            loaded_gen, loaded_active, is_corrupt, _file_fence_lost = await asyncio.to_thread(
                self._read_host_runner_state_file_sync
            )
            corrupt_stopped: list[int] = []
            corrupt_remaining: list[int] = []
            corrupt_scan_confirmed = True
            if is_corrupt:
                corrupt_stopped, corrupt_remaining, corrupt_scan_confirmed = await asyncio.to_thread(
                    self._enter_fence_lost_on_corrupt_state_sync
                )
            else:
                if marker_exists:
                    self._host_fence_lost = True
                    self._host_max_seen_generation = 0
                elif not self._host_fence_lost and loaded_gen > self._host_max_seen_generation:
                    self._host_max_seen_generation = loaded_gen
                for pgid, info in loaded_active.items():
                    self._host_active_runs.setdefault(pgid, info)

            if self._host_fence_lost and (
                raw_gen is None or isinstance(raw_gen, bool) or not isinstance(raw_gen, int) or raw_gen < 1
            ):
                return 400, {
                    "ok": False,
                    "confirmed": False,
                    "error": "generation must be a positive integer when recovering from fence_lost",
                }

            # Mark all active pgids as killed by host-kill and close any open stdin pipes.
            for pgid, proc in list(self._host_running_procs.items()):
                self._host_killed_pgids.add(pgid)
                stdin_pipe = getattr(proc, "stdin", None)
                if stdin_pipe is not None:
                    try:
                        stdin_pipe.close()
                    except Exception:
                        pass

            if self._host_fence_lost:
                if is_corrupt:
                    stopped_pgids = corrupt_stopped
                    remaining_pgids = corrupt_remaining
                    scan_confirmed = corrupt_scan_confirmed
                else:
                    stopped_pgids, remaining_pgids, remaining_active, scan_confirmed = await asyncio.to_thread(
                        _scan_and_stop_fence_lost_pgids_sync,
                        Path(self.cfg.data_tasks_data_root).resolve(),
                        active_runs=self._host_active_runs,
                        sigterm_grace_s=self.cfg.host_task_sigterm_grace_s,
                        ps_list_fn=self._get_ps_list_fn(),
                    )
                    self._host_active_runs = remaining_active
                    for pgid in stopped_pgids:
                        self._host_running_procs.pop(pgid, None)

                confirmed = len(remaining_pgids) == 0 and scan_confirmed
                if confirmed:
                    self._host_fence_lost = False
                    self._host_max_seen_generation = int(raw_gen)
                    await asyncio.to_thread(self._write_host_runner_state_file_sync)
                    await asyncio.to_thread(self._remove_fence_lost_marker_file_sync)
                else:
                    self._host_fence_lost = True
                    self._host_max_seen_generation = 0
                    if await asyncio.to_thread(self._has_fence_lost_marker_file_sync):
                        await asyncio.to_thread(self._write_host_runner_state_file_sync)
            else:
                if isinstance(raw_gen, int) and raw_gen > self._host_max_seen_generation:
                    self._host_max_seen_generation = raw_gen
                await asyncio.to_thread(self._write_host_runner_state_file_sync)
                stopped_pgids, remaining_pgids = await asyncio.to_thread(
                    _stop_and_verify_host_pgids_sync,
                    self._host_active_runs,
                    data_root=Path(self.cfg.data_tasks_data_root).resolve(),
                    sigterm_grace_s=self.cfg.host_task_sigterm_grace_s,
                    ps_list_fn=self._get_ps_list_fn(),
                )
                for pgid in stopped_pgids:
                    self._host_active_runs.pop(pgid, None)
                    self._host_running_procs.pop(pgid, None)
                confirmed = len(remaining_pgids) == 0
                await asyncio.to_thread(self._write_host_runner_state_file_sync)

            return 200, {
                "ok": confirmed,
                "confirmed": confirmed,
                "max_seen_generation": self._host_max_seen_generation,
                "stopped_pgids": stopped_pgids,
                "remaining_pgids": remaining_pgids,
                **({} if confirmed else {"error": "process_group_still_alive"}),
            }

    async def handle_data_task_host_run(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Handle `POST /internal/data-tasks/host-run` (§2.3 item 3).

        Serializes generation validation and state-file registration under `self._host_runner_lock`,
        launches the task through the `--dalton-host-task-gate` control-pipe wrapper, streams and
        redacts stdout/stderr in real time, and enforces total and no-output timeouts.
        """
        raw_gen = body.get("generation")
        if isinstance(raw_gen, bool) or not isinstance(raw_gen, int) or raw_gen < 1:
            return 400, {"ok": False, "error": "generation must be a positive integer"}
        generation = int(raw_gen)

        raw_run_id = body.get("run_id", "")
        if isinstance(raw_run_id, bool) or not isinstance(raw_run_id, (int, str)):
            return 400, {"ok": False, "error": "run_id must be a string or integer"}
        run_id: int | str = raw_run_id if isinstance(raw_run_id, int) else str(raw_run_id).strip()

        job_key = str(body.get("job_key") or "").strip()
        if not job_key:
            return 400, {"ok": False, "error": "job_key is required"}

        host_mode = str(body.get("host_mode") or "mirror").strip().lower()
        if host_mode not in ("mirror", "run"):
            return 400, {"ok": False, "error": "host_mode must be 'mirror' or 'run'"}

        scheduled_slot_utc = body.get("scheduled_slot_utc")
        if scheduled_slot_utc is None:
            scheduled_slot_utc = datetime.now(timezone.utc).isoformat()

        raw_timeout = body.get("timeout", body.get("timeout_seconds", 900))
        if raw_timeout is None:
            timeout_s = 900.0
        elif isinstance(raw_timeout, (int, float)) and not isinstance(raw_timeout, bool) and float(raw_timeout) > 0:
            timeout_s = float(raw_timeout)
        else:
            return 400, {"ok": False, "error": "timeout must be a positive number"}

        raw_no_output = body.get("no_output_timeout", body.get("no_output_timeout_seconds", 420))
        if raw_no_output is None:
            no_output_timeout_s: float | None = None
        elif isinstance(raw_no_output, (int, float)) and not isinstance(raw_no_output, bool) and float(raw_no_output) > 0:
            no_output_timeout_s = float(raw_no_output)
        else:
            return 400, {"ok": False, "error": "no_output_timeout must be a positive number or null"}

        data_root = Path(self.cfg.data_tasks_data_root).resolve()
        ocw_root = Path(self.cfg.research_home).expanduser().resolve()
        py_bin = self._resolve_repo_python_bin()

        async with self._host_runner_lock:
            if self._is_host_runner_draining():
                return 503, {
                    "ok": False,
                    "rejected": True,
                    "error": "service_draining",
                    "draining": True,
                }

            marker_exists = await asyncio.to_thread(self._has_fence_lost_marker_file_sync)
            loaded_gen, loaded_active, is_corrupt, _file_fence_lost = await asyncio.to_thread(
                self._read_host_runner_state_file_sync
            )
            if is_corrupt:
                await asyncio.to_thread(self._enter_fence_lost_on_corrupt_state_sync)
            elif marker_exists:
                self._host_fence_lost = True
                self._host_max_seen_generation = 0
                for pgid, info in loaded_active.items():
                    self._host_active_runs.setdefault(pgid, info)
            elif not self._host_fence_lost:
                if loaded_gen > self._host_max_seen_generation:
                    self._host_max_seen_generation = loaded_gen
                for pgid, info in loaded_active.items():
                    self._host_active_runs.setdefault(pgid, info)

            if self._host_fence_lost:
                return 409, {
                    "ok": False,
                    "rejected": True,
                    "error": "fence_lost",
                }

            if generation < self._host_max_seen_generation:
                return 409, {
                    "ok": False,
                    "rejected": True,
                    "error": "stale_generation",
                    "generation": generation,
                    "max_seen_generation": self._host_max_seen_generation,
                }

            # If any previous process group is still recorded, verify it has exited before accepting a new host-run.
            if self._host_active_runs:
                lingering_pgids = sorted(self._host_active_runs.keys())
                if any(p in self._host_running_procs for p in lingering_pgids):
                    return 409, {
                        "ok": False,
                        "rejected": True,
                        "error": "host_runner_busy",
                        "active_pgids": lingering_pgids,
                    }
                stopped_lingering, remaining_lingering = await asyncio.to_thread(
                    _stop_and_verify_host_pgids_sync,
                    self._host_active_runs,
                    data_root=data_root,
                    sigterm_grace_s=self.cfg.host_task_sigterm_grace_s,
                    ps_list_fn=self._get_ps_list_fn(),
                )
                for p in stopped_lingering:
                    self._host_active_runs.pop(p, None)
                if remaining_lingering:
                    await asyncio.to_thread(self._write_host_runner_state_file_sync)
                    return 409, {
                        "ok": False,
                        "rejected": True,
                        "error": "previous_process_group_not_exited",
                        "remaining_pgids": remaining_lingering,
                    }

            self._host_max_seen_generation = max(self._host_max_seen_generation, generation)

            # ``host_mode`` defaults to mirror. Only the two Bloomberg jobs may
            # use it. Every other job is rejected before a process is started.
            if host_mode == "mirror" and job_key not in BBG_HOST_JOB_KEYS:
                return 400, {
                    "ok": False,
                    "rejected": True,
                    "error": "host_command_rejected",
                }

            host_workspace_env = str(data_root)
            if self._host_task_command_override is not None:
                gate_spec = {
                    "mode": "command",
                    "job_key": job_key,
                    "command_argv": [str(x) for x in self._host_task_command_override],
                    "cwd": str(data_root),
                }
            elif host_mode == "mirror":
                gate_spec = {
                    "mode": "mirror",
                    "job_key": job_key,
                    "ocw_root": str(ocw_root),
                    "data_root": str(data_root),
                    "scheduled_slot_utc": str(scheduled_slot_utc),
                    "timeout_s": timeout_s,
                    "poll_interval_s": float(self.cfg.host_task_mirror_poll_interval_s),
                }
            else:
                try:
                    run_spec = resolve_host_run_command_spec(
                        job_key=job_key,
                        command_argv=body.get("command_argv"),
                        cwd=body.get("cwd"),
                        data_root=data_root,
                        ocw_root=ocw_root,
                    )
                except HostCommandRejected as exc:
                    detail = str(exc)
                    logger.warning("Host task rejected (job_key=%s): %s", job_key, detail)
                    return 400, {
                        "ok": False,
                        "rejected": True,
                        "error": "host_command_rejected",
                        "detail": detail,
                    }
                host_workspace_env = str(run_spec["workspace_env"])
                gate_spec = {
                    "mode": "command",
                    "job_key": job_key,
                    "command_argv": list(run_spec["command_argv"]),
                    "cwd": str(run_spec["cwd"]),
                }

            # DALTON-HOOK(host-job-secrets): validate host-task Vault secrets & plain env against manifest.yaml
            accepted_secrets, manifest_plain_env = _resolve_host_task_env_from_manifest(
                job_key,
                requested_secrets=body.get("secrets"),
            )
            child_env = bridge_subprocess_env.build_host_task_subprocess_env(
                dict(os.environ),
                allowed_secrets=accepted_secrets,
                plain_env=manifest_plain_env,
            )
            run_outbox_file = data_root / ".dalton-runs" / str(run_id) / "outbox.json"
            run_outbox_file.parent.mkdir(parents=True, exist_ok=True)
            data_root.mkdir(parents=True, exist_ok=True)
            outbox_staging_dir = _create_host_outbox_staging_dir()  # DALTON-HOOK(host-job-secrets)
            staging_outbox_file = outbox_staging_dir / "outbox.json"
            child_env["DALTON_RUN_ID"] = str(run_id)
            child_env["DALTON_RUN_DIR"] = str(run_outbox_file.parent)
            child_env["DALTON_OUTBOX_FILE"] = str(staging_outbox_file)
            if host_mode == "run":
                child_env["OPENCLAW_WORKSPACE"] = host_workspace_env
                child_env["DALTON_PYTHON_BIN"] = str(os.environ.get("DALTON_PYTHON_BIN") or py_bin)
                child_env["TZ"] = "America/New_York"
                child_env["DALTON_NO_DIRECT_SEND"] = "1"
            else:
                child_env.setdefault("TZ", "America/New_York")
                child_env["DALTON_NO_DIRECT_SEND"] = "1"

            try:
                proc = await asyncio.create_subprocess_exec(
                    py_bin,
                    "-u",
                    str(self._host_gate_script_path()),
                    HOST_TASK_GATE_FLAG,
                    json.dumps(gate_spec, ensure_ascii=False),
                    cwd=str(data_root),
                    env=child_env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                )
            except Exception:
                shutil.rmtree(outbox_staging_dir, ignore_errors=True)
                raise
            pgid = int(proc.pid)
            leader_lstart: str | None = None
            try:
                leader_lstart = await asyncio.to_thread(
                    _get_process_leader_lstart_sync,
                    pgid,
                    ps_list_fn=self._get_ps_list_fn(),
                )
                if not leader_lstart:
                    raise RuntimeError("leader_lstart_unavailable")
                self._host_active_runs[pgid] = {
                    "pgid": pgid,
                    "pid": pgid,
                    "lstart": leader_lstart,
                    "generation": generation,
                    "run_id": run_id,
                    "job_key": job_key,
                    "host_mode": host_mode,
                    "started_at": datetime.now(timezone.utc).isoformat(),
                }
                self._host_running_procs[pgid] = proc
                wrote_state = await asyncio.to_thread(self._write_host_runner_state_file_sync)
                if wrote_state is False or not self._can_write_host_runner_state_file():
                    raise PermissionError("owner_lock_not_held")
                if self._host_abort_before_gate_release:
                    raise RuntimeError("aborted_before_gate_release")
                if proc.stdin is not None:
                    proc.stdin.write(b"GO\n")
                    await proc.stdin.drain()
                    proc.stdin.close()
            except Exception as exc:
                shutil.rmtree(outbox_staging_dir, ignore_errors=True)
                if proc.stdin is not None:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    pass
                stopped, _remaining = await asyncio.to_thread(
                    _stop_and_verify_host_pgids_sync,
                    [{"pgid": pgid, "lstart": leader_lstart}],
                    data_root=data_root,
                    sigterm_grace_s=1.0,
                    ps_list_fn=self._get_ps_list_fn(),
                )
                if pgid in stopped:
                    self._host_active_runs.pop(pgid, None)
                    self._host_running_procs.pop(pgid, None)
                try:
                    if not self._host_fence_lost:
                        await asyncio.to_thread(self._write_host_runner_state_file_sync)
                except Exception:
                    pass
                if isinstance(exc, PermissionError) and str(exc) == "owner_lock_not_held":
                    return 503, {
                        "ok": False,
                        "error": "owner_lock_not_held",
                    }
                return 500, {
                    "ok": False,
                    "error": f"gate_registration_failed:{type(exc).__name__}",
                }

            self._host_inflight_runs = int(getattr(self, "_host_inflight_runs", 0)) + 1

        redactor = _HostTaskVaultRedactor(accepted_secrets.values())  # DALTON-HOOK(host-job-secrets)
        timed_out = False
        timeout_kind: str | None = None
        exit_code: int = 1
        stdout_text = ""
        stderr_text = ""

        try:
            exit_code, timed_out, timeout_kind, stdout_text, stderr_text = (
                await _stream_and_wait_host_proc(
                    proc=proc,
                    pgid=pgid,
                    leader_lstart=leader_lstart,
                    data_root=data_root,
                    redactor=redactor,
                    timeout_s=timeout_s,
                    no_output_timeout_s=no_output_timeout_s,
                    sigterm_grace_s=self.cfg.host_task_sigterm_grace_s,
                    ps_list_fn=self._get_ps_list_fn(),
                )
            )
            stdout_text = redactor.redact_text(stdout_text)
            stderr_text = redactor.redact_text(stderr_text)
            combined_tail = stdout_text
            if stderr_text:
                combined_tail = (stdout_text.rstrip("\n") + "\n" + stderr_text) if stdout_text else stderr_text
            combined_tail = redactor.redact_text(combined_tail)
            # DALTON-HOOK(host-job-secrets): drain staging outbox into memory, delete staging file, redact, then atomically write final outbox
            try:
                await asyncio.to_thread(
                    _finalize_host_run_outbox_file,
                    staging_outbox_file,
                    run_outbox_file,
                    redactor,
                )
            except Exception as exc:
                logger.warning(
                    "Host task outbox redaction failed (run_id=%s job_key=%s error=%s)",
                    run_id,
                    job_key,
                    type(exc).__name__,
                )
                try:
                    if run_outbox_file.exists() or run_outbox_file.is_symlink():
                        run_outbox_file.unlink()
                except OSError:
                    pass
                return 500, {
                    "ok": False,
                    "error": "outbox_redaction_failed",
                    "outbox_redaction_failed": True,
                    "run_id": run_id,
                    "job_key": job_key,
                    "generation": generation,
                    "exit_code": int(exit_code),
                    "timed_out": bool(timed_out),
                    "timeout_kind": timeout_kind,
                    "stdout": stdout_text,
                    "stderr": stderr_text,
                    "log_tail": combined_tail,
                }
        finally:
            shutil.rmtree(outbox_staging_dir, ignore_errors=True)
            async with self._host_runner_lock:
                self._host_running_procs.pop(pgid, None)
                if pgid in self._host_active_runs:
                    stopped_end, _remaining_end = await asyncio.to_thread(
                        _stop_and_verify_host_pgids_sync,
                        [self._host_active_runs[pgid]],
                        data_root=data_root,
                        sigterm_grace_s=self.cfg.host_task_sigterm_grace_s,
                        ps_list_fn=self._get_ps_list_fn(),
                    )
                    if pgid in stopped_end:
                        self._host_active_runs.pop(pgid, None)
                    try:
                        if not self._host_fence_lost:
                            await asyncio.to_thread(self._write_host_runner_state_file_sync)
                    except Exception as exc:
                        logger.warning("Failed updating host runner state file after run: %s", type(exc).__name__)
                self._host_inflight_runs = max(0, int(getattr(self, "_host_inflight_runs", 0)) - 1)

        killed_by_host_kill = pgid in self._host_killed_pgids
        self._host_killed_pgids.discard(pgid)
        # The run is over only once its whole group is gone; a group the final
        # check could not confirm stays registered, and the scheduler must not
        # free the slot on this answer (it kills and confirms first).
        exit_confirmed = pgid not in self._host_active_runs
        return 200, {
            "ok": exit_code == 0 and not timed_out and not killed_by_host_kill,
            "run_id": run_id,
            "job_key": job_key,
            "generation": generation,
            "exit_code": int(exit_code),
            "timed_out": bool(timed_out),
            "timeout_kind": timeout_kind,
            "killed_by_host_kill": bool(killed_by_host_kill),
            "exit_confirmed": bool(exit_confirmed),
            "stdout": stdout_text,
            "stderr": stderr_text,
            "log_tail": combined_tail,
        }


class HostTaskManager(HostRunnerMixin):
    """Concrete host data-task state manager used by ``host_task_daemon.py``."""

    def __init__(
        self,
        cfg: HostRunnerConfig,
        *,
        gate_script_path: Path | None = None,
    ) -> None:
        self.cfg = cfg
        self._custom_gate_script_path = (
            Path(gate_script_path).resolve() if gate_script_path is not None else None
        )
        self._init_host_runner_state()

    def _host_gate_script_path(self) -> Path:
        if self._custom_gate_script_path is not None:
            return self._custom_gate_script_path
        return super()._host_gate_script_path()

    def _resolve_repo_python_bin(self) -> str:
        if self.cfg.repo_python.is_file() and os.access(self.cfg.repo_python, os.X_OK):
            return str(self.cfg.repo_python)
        if os.path.exists(self.cfg.python_bin):
            return self.cfg.python_bin
        return sys.executable

    @property
    def draining(self) -> bool:
        return bool(self._host_runner_draining)

    @property
    def state_synced_after_drain(self) -> bool:
        return bool(self._host_state_synced_after_drain)

    def active_pgids(self) -> list[int]:
        return sorted(
            {int(p) for p in self._host_active_runs.keys()}
            | {int(p) for p in self._host_running_procs.keys()}
        )

    def active_run_count(self) -> int:
        return max(len(self.active_pgids()), int(self._host_inflight_runs))

    def ready_to_release_lock(self) -> bool:
        return bool(
            self._host_runner_draining
            and self.active_run_count() == 0
            and self._host_state_synced_after_drain
        )

    def _prune_naturally_exited_untracked_pgids_sync(self) -> list[int]:
        """Non-destructively prune recorded pgids (without a local proc handle) that have naturally exited."""
        untracked = [
            pgid for pgid in sorted(self._host_active_runs.keys())
            if pgid not in self._host_running_procs
        ]
        if not untracked:
            return []
        list_fn = self._get_ps_list_fn()
        for pgid in untracked:
            _reap_pgid_zombies(pgid)
        rows = _normalize_ps_rows(list_fn())
        if rows is None:
            return untracked
        self_pid = os.getpid()
        alive_pgids = {r_pgid for (pid, r_pgid, _lstart, _cmd) in rows if pid != self_pid}
        still_alive: list[int] = []
        for pgid in untracked:
            if pgid in alive_pgids:
                still_alive.append(pgid)
            else:
                self._host_active_runs.pop(pgid, None)
        return still_alive

    async def begin_drain(self) -> None:
        """Stop accepting new host-run requests immediately."""
        async with self._host_runner_lock:
            self._host_runner_draining = True
            self._host_state_synced_after_drain = False

    async def cancel_drain(self) -> dict[str, Any]:
        """Clear draining flag so the daemon resumes accepting new host-run requests."""
        self._host_drain_epoch = int(getattr(self, "_host_drain_epoch", 0)) + 1
        async with self._host_runner_lock:
            self._host_runner_draining = False
            self._host_state_synced_after_drain = False
            return self.drain_status_snapshot()

    def drain_status_snapshot(self) -> dict[str, Any]:
        """Return a non-mutating snapshot of drain and active task status."""
        active_pgids = self.active_pgids()
        active_runs = self.active_run_count()
        ready = self.ready_to_release_lock()
        return {
            "draining": bool(self._host_runner_draining),
            "active_runs": active_runs,
            "active_pgids": active_pgids,
            "state_synced": bool(self._host_state_synced_after_drain),
            "ready_to_release_lock": ready,
            "ready_for_handoff": ready,
            "max_seen_generation": int(self._host_max_seen_generation),
            "fence_lost": bool(self._host_fence_lost),
            "state_file": str(self._host_runner_state_file()),
        }

    async def _acquire_host_runner_lock_before(
        self,
        deadline: float,
        *,
        allow_zero_timeout: bool = False,
    ) -> bool:
        """Acquire ``self._host_runner_lock`` without exceeding ``deadline``."""
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            if not allow_zero_timeout:
                return False
            remaining = 0.0
        try:
            async with asyncio.timeout(remaining):
                await self._host_runner_lock.acquire()
            return True
        except TimeoutError:
            return False

    async def drain_and_sync(
        self,
        *,
        timeout_s: float = 30.0,
        poll_interval_s: float = 0.05,
    ) -> tuple[int, dict[str, Any]]:
        """Stop intake, wait for started process groups to exit naturally, fsync state, and report lock-release readiness.

        Does NOT send kill signals to started process groups; waits for them to finish naturally
        up to ``timeout_s`` seconds (one shared deadline covers both acquiring the runner mutex
        and waiting for active runs to exit). Only once all started process groups have exited
        and the state file has been persisted with ``fsync`` does it report
        ``ready_to_release_lock=True``.
        """
        eff_timeout = max(0.0, float(timeout_s))
        eff_poll = max(0.005, float(poll_interval_s))
        deadline = time.monotonic() + eff_timeout

        drain_epoch = int(getattr(self, "_host_drain_epoch", 0))
        self._host_runner_draining = True
        self._host_state_synced_after_drain = False

        def _timeout_response() -> tuple[int, dict[str, Any]]:
            snap = self.drain_status_snapshot()
            return 409, {
                "ok": False,
                "status": "drain_timeout",
                "error": "drain_timeout",
                "timed_out": True,
                "timeout_s": eff_timeout,
                **snap,
                # A concurrent drain may have synced state; this response still reports not-ready.
                "state_synced": False,
                "ready_to_release_lock": False,
                "ready_for_handoff": False,
            }

        def _cancelled_response() -> tuple[int, dict[str, Any]]:
            snap = self.drain_status_snapshot()
            return 409, {
                "ok": False,
                "status": "drain_cancelled",
                "error": "drain_cancelled",
                "timed_out": False,
                "timeout_s": eff_timeout,
                **snap,
                "state_synced": False,
                "ready_to_release_lock": False,
                "ready_for_handoff": False,
            }

        first_attempt = True
        while True:
            if int(getattr(self, "_host_drain_epoch", 0)) != drain_epoch:
                return _cancelled_response()
            acquired = await self._acquire_host_runner_lock_before(
                deadline,
                allow_zero_timeout=first_attempt,
            )
            first_attempt = False
            if not acquired:
                if int(getattr(self, "_host_drain_epoch", 0)) != drain_epoch:
                    return _cancelled_response()
                return _timeout_response()
            try:
                if int(getattr(self, "_host_drain_epoch", 0)) != drain_epoch:
                    return _cancelled_response()
                self._host_runner_draining = True
                self._host_state_synced_after_drain = False
                if eff_timeout > 0.0 and time.monotonic() > deadline:
                    return _timeout_response()
                if self._host_inflight_runs == 0 and not self._host_running_procs:
                    if self._host_active_runs:
                        await asyncio.to_thread(self._prune_naturally_exited_untracked_pgids_sync)
                    if not self._host_active_runs:
                        if eff_timeout > 0.0 and time.monotonic() > deadline:
                            return _timeout_response()
                        await asyncio.to_thread(self._write_host_runner_state_file_sync)
                        self._host_state_synced_after_drain = True
                        snap = self.drain_status_snapshot()
                        return 200, {
                            "ok": True,
                            "status": "drained",
                            "timed_out": False,
                            "timeout_s": eff_timeout,
                            **snap,
                        }
            finally:
                self._host_runner_lock.release()

            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return _timeout_response()
            await asyncio.sleep(min(eff_poll, remaining))
