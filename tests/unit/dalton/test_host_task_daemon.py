"""Unit tests for Batch 5 standalone host task daemon (`scripts/dalton/ops/prod/host_task_daemon.py`).

Covers (§6.6, §7.1 item 5):
1. Lock-before-construct-and-recover: when an existing process holds
   `<data_root>/.dalton-host-runner.owner.lock` (verified with a real subprocess),
   starting the daemon fails fast BEFORE constructing `HostTaskManager`, reading
   `.dalton-host-runner-state.json`, or running `recover_host_runner_state_sync()`.
2. State recovery after lock acquisition: continues `max_seen_generation` and
   enforces `fence_lost` protection (corrupt state archive, marker file persistence,
   Dalton-only process group scan, `409 fence_lost` rejection, and `host-kill` recovery).
3. Drain endpoint & lifecycle: stops accepting new runs (`503 service_draining`),
   waits for already-started process groups to finish naturally, `fsync`s the state
   file before reporting `ready_to_release_lock: true`, and returns explicit
   `409 drain_timeout` when timeout expires while runs are still active.
4. Parity between `ResearchDataBridge` and `HostTaskDaemonRuntime` using the exact
   same shared `scripts/dalton/research_runtime/host_runner` module.
5. HTTP `/healthz`, admin token auth (`401`/`403`/`200`), and LaunchAgent plist
   template & atomic rendering (no installation).
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
import time
from typing import Any
from unittest.mock import create_autospec

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
DAEMON_SCRIPT = REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "host_task_daemon.py"
PLIST_TEMPLATE = (
    REPO_ROOT / "scripts" / "dalton" / "launchd" / "com.dalton.host-task-daemon.plist.template"
)

import scripts.dalton.bridge_subprocess_env as bridge_subprocess_env_mod  # noqa: E402
import scripts.dalton.ops.prod.host_task_daemon as daemon_mod  # noqa: E402
import scripts.dalton.researchdata_bridge as bridge_mod  # noqa: E402
from scripts.dalton.research_runtime import host_runner as shared_host_runner  # noqa: E402


def _make_bbg_script(data_root: Path, body: str) -> Path:
    scripts_dir = data_root / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    script = scripts_dir / "bbg_remote_refresh.sh"
    script.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body + "\n", encoding="utf-8")
    script.chmod(0o755)
    return script


def _attach_live_ps_autospec(
    runner_obj: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[int, tuple[str, str]]:
    """Attach a deterministic `create_autospec(_list_host_processes_ps)` tracking real spawned gate pgids."""
    tracked: dict[int, tuple[str, str]] = {}
    orig_create = asyncio.create_subprocess_exec

    async def _wrapped_create(*args: Any, **kwargs: Any) -> Any:
        proc = await orig_create(*args, **kwargs)
        pgid = int(proc.pid)
        tracked[pgid] = (
            "Tue Dec  1 02:00:00 2026",
            " ".join(str(a) for a in args),
        )
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _wrapped_create)

    def _ps_rows() -> list[tuple[int, int, str, str]]:
        rows: list[tuple[int, int, str, str]] = []
        for pgid, (lstart, cmd) in list(tracked.items()):
            shared_host_runner._reap_pgid_zombies(pgid)
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                tracked.pop(pgid, None)
                continue
            except PermissionError:
                pass
            rows.append((pgid, pgid, lstart, cmd))
        return rows

    runner_obj._host_ps_list_fn = create_autospec(
        shared_host_runner._list_host_processes_ps,
        side_effect=_ps_rows,
    )
    return tracked


async def _drive_daemon_http(
    runtime: daemon_mod.HostTaskDaemonRuntime,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Feed one HTTP/1.1 request through `daemon_mod._handle_client` via in-memory StreamReader + autospecced StreamWriter."""
    if body is None:
        body_bytes = b""
    elif isinstance(body, str):
        body_bytes = body.encode("utf-8")
    else:
        body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req_headers = {
        "Host": "127.0.0.1:8952",
        "Connection": "close",
        "Content-Length": str(len(body_bytes)),
    }
    if body is not None:
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    lines = [f"{method.upper()} {path} HTTP/1.1"]
    for hk, hv in req_headers.items():
        lines.append(f"{hk}: {hv}")
    raw_req = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body_bytes

    reader = asyncio.StreamReader()
    reader.feed_data(raw_req)
    reader.feed_eof()
    writer = create_autospec(asyncio.StreamWriter, instance=True)
    await daemon_mod._handle_client(runtime, reader, writer)
    written = b"".join(call.args[0] for call in writer.write.call_args_list)
    status_line = written.split(b"\r\n", 1)[0].decode("utf-8")
    status_code = int(status_line.split(" ")[1])
    resp_body = written.split(b"\r\n\r\n", 1)[1]
    return status_code, json.loads(resp_body.decode("utf-8"))


def _spawn_real_lock_holder(data_root: Path, *, service_name: str = "com.dalton.researchdata-bridge") -> tuple[subprocess.Popen[str], int]:
    """Spawn a real OS subprocess holding `<data_root>/.dalton-host-runner.owner.lock` until stdin closes."""
    holder_code = (
        "import sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(REPO_ROOT / 'scripts' / 'dalton')!r})\n"
        "from research_runtime.host_runner import HostRunnerOwnerLock\n"
        "lock = HostRunnerOwnerLock(Path(sys.argv[1]), service_name=sys.argv[2])\n"
        "meta = lock.acquire(timeout_s=0.0)\n"
        "print(f'LOCKED {meta.pid}', flush=True)\n"
        "sys.stdin.read()\n"
        "lock.release()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", holder_code, str(data_root), service_name],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    ready_line = proc.stdout.readline().strip()
    assert ready_line.startswith("LOCKED "), f"Lock holder failed to acquire lock: {ready_line!r}"
    holder_pid = int(ready_line.split()[1])
    return proc, holder_pid


@pytest.mark.asyncio
async def test_daemon_startup_blocked_before_manager_and_recovery_when_real_subprocess_holds_lock(
    tmp_path: Path,
) -> None:
    """When a real OS subprocess holds `.dalton-host-runner.owner.lock`, daemon startup fails BEFORE
    constructing `HostTaskManager`, reading `.dalton-host-runner-state.json`, or running recovery.
    """
    data_root = tmp_path / "openclaw-data"
    data_root.mkdir(parents=True, exist_ok=True)
    # Place a corrupt state file on disk: if recovery ran, it would archive it and create fence_lost marker.
    state_file = data_root / shared_host_runner.HOST_TASK_STATE_FILENAME
    corrupt_content = "{corrupt-must-never-be-read-when-lock-busy"
    state_file.write_text(corrupt_content, encoding="utf-8")
    marker_file = data_root / shared_host_runner.HOST_TASK_FENCE_LOST_FILENAME

    holder_proc, holder_pid = _spawn_real_lock_holder(
        data_root,
        service_name="com.dalton.researchdata-bridge",
    )
    try:
        # 1. In-process runtime check with autospec manager factory: must never be called
        manager_factory = create_autospec(daemon_mod.HostTaskManager)
        cfg = daemon_mod.HostTaskDaemonConfig(
            host="127.0.0.1",
            port=0,
            data_tasks_data_root=data_root,
            research_home=tmp_path / "research-home",
            repo_python=Path(sys.executable),
            admin_token="test-daemon-admin-token",
            lock_timeout_s=0.0,
        )
        runtime = daemon_mod.HostTaskDaemonRuntime(cfg, manager_factory=manager_factory)
        with pytest.raises(daemon_mod.HostRunnerLockBusyError) as exc_info:
            await runtime.start()

        err_msg = str(exc_info.value)
        assert str(holder_pid) in err_msg
        assert "com.dalton.researchdata-bridge" in err_msg
        assert shared_host_runner.HOST_RUNNER_OWNER_LOCK_FILENAME in err_msg
        assert manager_factory.call_count == 0
        assert runtime.manager is None
        assert runtime.owner_lock_held is False

        # Corrupt state file must remain untouched (proving neither read nor recovery happened)
        assert state_file.read_text(encoding="utf-8") == corrupt_content
        assert not marker_file.exists()
        assert list(data_root.glob(".dalton-host-runner-state.json.corrupt-*")) == []

        # 2. Real CLI subprocess check: exits immediately with clear error and zero state mutation
        cli_res = subprocess.run(
            [
                sys.executable,
                str(DAEMON_SCRIPT),
                "--data-root",
                str(data_root),
                "--research-home",
                str(tmp_path / "research-home"),
                "--port",
                "0",
                "--lock-timeout",
                "0",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert cli_res.returncode != 0
        assert str(holder_pid) in cli_res.stderr
        assert shared_host_runner.HOST_RUNNER_OWNER_LOCK_FILENAME in cli_res.stderr
        assert state_file.read_text(encoding="utf-8") == corrupt_content
        assert not marker_file.exists()
    finally:
        if holder_proc.stdin is not None:
            holder_proc.stdin.close()
        holder_proc.wait(timeout=10)

    # 3. Once the old process exits and releases the lock, daemon acquires it cleanly
    state_file.write_text(
        json.dumps({"fence_lost": False, "max_seen_generation": 4, "pgids": [], "active_runs": []}),
        encoding="utf-8",
    )
    runtime_after = daemon_mod.HostTaskDaemonRuntime(cfg)
    try:
        rec = await runtime_after.start()
        assert runtime_after.owner_lock_held is True
        assert runtime_after.manager is not None
        assert rec["max_seen_generation"] == 4
        assert rec["fence_lost"] is False
    finally:
        await runtime_after.close()
    assert runtime_after.owner_lock_held is False


@pytest.mark.asyncio
async def test_daemon_recovery_preserves_max_seen_generation_and_enforces_fence_lost(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After acquiring the lock, daemon continues `max_seen_generation` and enforces `fence_lost`."""
    # Part A: Healthy state file -> max_seen_generation preserved and stale generation rejected
    data_root_ok = tmp_path / "healthy-data"
    data_root_ok.mkdir(parents=True, exist_ok=True)
    _make_bbg_script(data_root_ok, 'echo \'{"ok": true, "run": "gen18"}\'')
    state_ok = data_root_ok / shared_host_runner.HOST_TASK_STATE_FILENAME
    state_ok.write_text(
        json.dumps(
            {
                "fence_lost": False,
                "max_seen_generation": 17,
                "pgids": [],
                "active_runs": [],
            }
        ),
        encoding="utf-8",
    )

    cfg_ok = daemon_mod.HostTaskDaemonConfig(
        host="127.0.0.1",
        port=0,
        data_tasks_data_root=data_root_ok,
        research_home=tmp_path / "research-home",
        repo_python=Path(sys.executable),
        admin_token="test-admin-tok",
        host_task_sigterm_grace_s=0.1,
    )
    rt_ok = daemon_mod.HostTaskDaemonRuntime(cfg_ok)
    try:
        rec_ok = await rt_ok.start()
        assert rec_ok["max_seen_generation"] == 17
        assert rec_ok["fence_lost"] is False
        assert rec_ok["confirmed"] is True
        assert rt_ok.manager is not None
        _attach_live_ps_autospec(rt_ok.manager, monkeypatch)

        stale_code, stale_resp = await rt_ok.manager.handle_data_task_host_run(
            {
                "generation": 16,
                "run_id": "stale-run",
                "job_key": "bbg-data-pull-asia",
                "host_mode": "run",
                "timeout": 15,
            }
        )
        assert stale_code == 409
        assert stale_resp["error"] == "stale_generation"
        assert stale_resp["max_seen_generation"] == 17

        ok_code, ok_resp = await rt_ok.manager.handle_data_task_host_run(
            {
                "generation": 18,
                "run_id": "fresh-run",
                "job_key": "bbg-data-pull-asia",
                "host_mode": "run",
                "timeout": 15,
            }
        )
        assert ok_code == 200
        assert ok_resp["ok"] is True
        persisted = json.loads(state_ok.read_text(encoding="utf-8"))
        assert persisted["max_seen_generation"] == 18
        assert persisted["fence_lost"] is False
        assert persisted["active_runs"] == []
    finally:
        await rt_ok.close()

    # Part B: Corrupt state file -> enters fence_lost, signals only Dalton pgids, blocks host-run, recovers on host-kill
    data_root_bad = tmp_path / "corrupt-data"
    data_root_bad.mkdir(parents=True, exist_ok=True)
    state_bad = data_root_bad / shared_host_runner.HOST_TASK_STATE_FILENAME
    marker_bad = data_root_bad / shared_host_runner.HOST_TASK_FENCE_LOST_FILENAME
    state_bad.write_text("{broken-json", encoding="utf-8")

    killpg_calls: list[tuple[int, int]] = []
    alive_pgids: set[int] = {9101, 9102}

    def _fake_killpg(pgid: int, sig: int) -> None:
        killpg_calls.append((pgid, int(sig)))
        alive_pgids.discard(pgid)

    monkeypatch.setattr(os, "killpg", create_autospec(os.killpg, side_effect=_fake_killpg))

    scan_rows = [
        (9101, 9101, "Tue Dec  1 02:00:00 2026", f"python3 {shared_host_runner.HOST_TASK_GATE_FLAG} spec"),
        (9102, 9102, "Tue Dec  1 02:00:01 2026", "bash /Users/everflow/.openclaw/workspace/scripts/bbg_remote_refresh.sh"),
    ]

    def _ps_scan() -> list[tuple[int, int, str, str]]:
        return [row for row in scan_rows if row[1] in alive_pgids]

    ps_spy = create_autospec(shared_host_runner._list_host_processes_ps, side_effect=_ps_scan)

    def _mgr_with_ps(runner_cfg: daemon_mod.HostRunnerConfig) -> daemon_mod.HostTaskManager:
        mgr = daemon_mod.HostTaskManager(runner_cfg)
        mgr._host_ps_list_fn = ps_spy
        return mgr

    cfg_bad = daemon_mod.HostTaskDaemonConfig(
        host="127.0.0.1",
        port=0,
        data_tasks_data_root=data_root_bad,
        research_home=tmp_path / "research-home",
        repo_python=Path(sys.executable),
        admin_token="test-admin-tok",
        host_task_sigterm_grace_s=0.05,
    )
    rt_bad = daemon_mod.HostTaskDaemonRuntime(cfg_bad, manager_factory=_mgr_with_ps)
    try:
        rec_bad = await rt_bad.start()
        assert rec_bad["fence_lost"] is True
        assert rec_bad["confirmed"] is False
        assert rec_bad["stopped_pgids"] == [9101]
        assert {p for p, _ in killpg_calls} == {9101}
        assert alive_pgids == {9102}
        assert marker_bad.is_file()
        assert len(list(data_root_bad.glob(".dalton-host-runner-state.json.corrupt-*"))) == 1
        assert rt_bad.health_payload()["fence_lost"] is True

        assert rt_bad.manager is not None
        blocked_code, blocked_resp = await rt_bad.manager.handle_data_task_host_run(
            {
                "generation": 20,
                "run_id": "blocked-by-fence",
                "job_key": "bbg-data-pull-asia",
                "host_mode": "run",
                "timeout": 15,
            }
        )
        assert blocked_code == 409
        assert blocked_resp["error"] == "fence_lost"

        kill_code, kill_resp = await rt_bad.manager.handle_data_task_host_kill({"generation": 25})
        assert kill_code == 200
        assert kill_resp["confirmed"] is True
        assert kill_resp["max_seen_generation"] == 25
        assert not marker_bad.exists()
        assert rt_bad.health_payload()["fence_lost"] is False
        assert rt_bad.health_payload()["max_seen_generation"] == 25
    finally:
        await rt_bad.close()


@pytest.mark.asyncio
async def test_daemon_drain_waits_for_started_run_fsyncs_state_and_reports_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drain stops accepting new runs, returns explicit timeout while a started task is active,
    waits for natural exit without killing it, fsyncs state file, and only then reports `ready_to_release_lock=True`.
    """
    data_root = tmp_path / "drain-data"
    data_root.mkdir(parents=True, exist_ok=True)
    started_flag = tmp_path / "task-started.flag"
    release_flag = tmp_path / "task-release.flag"
    _make_bbg_script(
        data_root,
        f'touch "{started_flag}"\n'
        f'while [ ! -f "{release_flag}" ]; do sleep 0.05; done\n'
        'echo \'{"ok": true, "drained_cleanly": true}\'',
    )

    cfg = daemon_mod.HostTaskDaemonConfig(
        host="127.0.0.1",
        port=0,
        data_tasks_data_root=data_root,
        research_home=tmp_path / "research-home",
        repo_python=Path(sys.executable),
        admin_token="drain-admin-secret",
        mcp_token="non-admin-mcp-secret",
        host_task_sigterm_grace_s=0.2,
    )
    rt = daemon_mod.HostTaskDaemonRuntime(cfg)
    await rt.start()
    try:
        assert rt.manager is not None
        _attach_live_ps_autospec(rt.manager, monkeypatch)

        auth_headers = {"Authorization": "Bearer drain-admin-secret"}

        # Verify HTTP auth contract (unauthenticated /healthz, 401/403 on admin routes)
        hz_code, hz_body = await _drive_daemon_http(rt, "GET", "/healthz")
        assert hz_code == 200
        assert hz_body["ok"] is True
        assert hz_body["service"] == "com.dalton.host-task-daemon"
        assert hz_body["owner_lock_held"] is True
        assert hz_body["active_runs"] == 0
        assert hz_body["draining"] is False

        noauth_code, _ = await _drive_daemon_http(
            rt, "POST", "/internal/data-tasks/drain", body={"timeout": 0}
        )
        assert noauth_code == 401

        mcp_code, _ = await _drive_daemon_http(
            rt,
            "POST",
            "/internal/data-tasks/drain",
            headers={"X-Dalton-Bridge-Token": "non-admin-mcp-secret"},
            body={"timeout": 0},
        )
        assert mcp_code == 403

        # Start a real long-running host task over HTTP
        run_task = asyncio.create_task(
            _drive_daemon_http(
                rt,
                "POST",
                "/internal/data-tasks/host-run",
                headers={"X-Dalton-Bridge-Token": "drain-admin-secret"},
                body={
                    "generation": 10,
                    "run_id": "drain-run-1",
                    "job_key": "bbg-data-pull-asia",
                    "host_mode": "run",
                    "timeout": 20,
                    "no_output_timeout": 20,
                },
            )
        )

        # Wait until child script is actually running
        deadline = asyncio.get_running_loop().time() + 10.0
        while not started_flag.exists():
            assert asyncio.get_running_loop().time() < deadline, "Host task did not start in time"
            await asyncio.sleep(0.05)

        hz_busy_code, hz_busy = await _drive_daemon_http(rt, "GET", "/healthz")
        assert hz_busy_code == 200
        assert hz_busy["active_runs"] == 1
        assert hz_busy["draining"] is False

        # 1. Drain with short timeout -> explicit 409 drain_timeout, ready_to_release_lock=False, task still alive
        to_code, to_body = await _drive_daemon_http(
            rt,
            "POST",
            "/internal/data-tasks/drain",
            headers=auth_headers,
            body={"timeout": 0.15},
        )
        assert to_code == 409
        assert to_body["ok"] is False
        assert to_body["status"] == "drain_timeout"
        assert to_body["timed_out"] is True
        assert to_body["draining"] is True
        assert to_body["ready_to_release_lock"] is False
        assert to_body["state_synced"] is False
        assert to_body["active_runs"] == 1
        assert len(to_body["active_pgids"]) == 1
        assert not run_task.done(), "Drain must wait for natural exit, not kill started process groups"

        # GET /internal/data-tasks/drain reports live status without mutating
        gd_code, gd_body = await _drive_daemon_http(
            rt,
            "GET",
            "/internal/data-tasks/drain",
            headers=auth_headers,
        )
        assert gd_code == 200
        assert gd_body["draining"] is True
        assert gd_body["active_runs"] == 1
        assert gd_body["ready_to_release_lock"] is False

        # 2. While draining, new host-run requests are rejected with 503 service_draining
        rej_code, rej_body = await _drive_daemon_http(
            rt,
            "POST",
            "/internal/data-tasks/host-run",
            headers=auth_headers,
            body={
                "generation": 11,
                "run_id": "rejected-during-drain",
                "job_key": "bbg-data-pull-asia",
                "host_mode": "run",
                "timeout": 10,
            },
        )
        assert rej_code == 503
        assert rej_body["error"] == "service_draining"
        assert rej_body["draining"] is True

        # 3. Spy on os.fsync (with create_autospec) to confirm fsync happens before drain reports ready
        fsync_calls: list[int] = []
        real_fsync = os.fsync

        def _spy_fsync(fd: int) -> None:
            fsync_calls.append(fd)
            real_fsync(fd)

        monkeypatch.setattr(os, "fsync", create_autospec(os.fsync, side_effect=_spy_fsync))

        drain_task = asyncio.create_task(
            _drive_daemon_http(
                rt,
                "POST",
                "/internal/data-tasks/drain",
                headers=auth_headers,
                body={"timeout": 5.0},
            )
        )
        await asyncio.sleep(0.1)
        assert not drain_task.done(), "Drain must not report ready while started run is still executing"

        # Let the started process group finish naturally
        release_flag.write_text("go\n", encoding="utf-8")

        run_code, run_body = await asyncio.wait_for(run_task, timeout=10.0)
        assert run_code == 200
        assert run_body["ok"] is True
        assert run_body["exit_code"] == 0
        assert run_body["exit_confirmed"] is True

        drain_code, drain_body = await asyncio.wait_for(drain_task, timeout=10.0)
        assert drain_code == 200
        assert drain_body["ok"] is True
        assert drain_body["status"] == "drained"
        assert drain_body["timed_out"] is False
        assert drain_body["draining"] is True
        assert drain_body["ready_to_release_lock"] is True
        assert drain_body["ready_for_handoff"] is True
        assert drain_body["state_synced"] is True
        assert drain_body["active_runs"] == 0
        assert drain_body["active_pgids"] == []
        assert drain_body["owner_lock_held"] is True
        assert len(fsync_calls) >= 1

        state_file = data_root / shared_host_runner.HOST_TASK_STATE_FILENAME
        persisted = json.loads(state_file.read_text(encoding="utf-8"))
        assert persisted["max_seen_generation"] == 10
        assert persisted["pgids"] == []
        assert persisted["active_runs"] == []
        assert persisted["fence_lost"] is False

        hz_done_code, hz_done = await _drive_daemon_http(rt, "GET", "/healthz")
        assert hz_done_code == 200
        assert hz_done["draining"] is True
        assert hz_done["active_runs"] == 0
        assert hz_done["ready_to_release_lock"] is True
        assert hz_done["state_synced"] is True
    finally:
        await rt.close()


@pytest.mark.asyncio
async def test_bridge_and_daemon_shared_module_produce_identical_responses_and_state_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bridge (`ResearchDataBridge`) and daemon (`HostTaskDaemonRuntime`) invoke the exact same shared
    `research_runtime.host_runner` implementation and produce identical responses and persisted state.
    """
    bridge_root = tmp_path / "bridge-data"
    daemon_root = tmp_path / "daemon-data"
    for root in (bridge_root, daemon_root):
        _make_bbg_script(root, 'echo \'{"ok": true, "source": "parity_test"}\'')
        (root / shared_host_runner.HOST_TASK_STATE_FILENAME).write_text(
            json.dumps(
                {
                    "fence_lost": False,
                    "max_seen_generation": 5,
                    "pgids": [],
                    "active_runs": [],
                }
            ),
            encoding="utf-8",
        )

    b_cfg = bridge_mod.BridgeConfig()
    b_cfg.admin_token = "parity-admin-token"
    b_cfg.data_tasks_data_root = bridge_root
    b_cfg.research_home = tmp_path / "research-home"
    b_cfg.repo_python = Path(sys.executable)
    b_cfg.host_task_sigterm_grace_s = 0.1
    b_cfg.host_runner_url = ""
    bridge = bridge_mod.ResearchDataBridge(b_cfg)
    assert bridge.acquire_host_runner_owner_lock()[0]

    d_cfg = daemon_mod.HostTaskDaemonConfig(
        host="127.0.0.1",
        port=0,
        data_tasks_data_root=daemon_root,
        research_home=tmp_path / "research-home",
        repo_python=Path(sys.executable),
        admin_token="parity-admin-token",
        host_task_sigterm_grace_s=0.1,
    )
    daemon_rt = daemon_mod.HostTaskDaemonRuntime(d_cfg)

    # Track real gate subprocesses for both runners with one shared autospec ps reader
    tracked_all: dict[int, tuple[str, str]] = {}
    orig_create = asyncio.create_subprocess_exec

    async def _wrapped_create(*args: Any, **kwargs: Any) -> Any:
        proc = await orig_create(*args, **kwargs)
        tracked_all[int(proc.pid)] = ("Tue Dec  1 02:10:00 2026", " ".join(str(a) for a in args))
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _wrapped_create)

    def _shared_ps() -> list[tuple[int, int, str, str]]:
        rows: list[tuple[int, int, str, str]] = []
        for pgid, (lstart, cmd) in list(tracked_all.items()):
            shared_host_runner._reap_pgid_zombies(pgid)
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                tracked_all.pop(pgid, None)
                continue
            except PermissionError:
                pass
            rows.append((pgid, pgid, lstart, cmd))
        return rows

    ps_autospec = create_autospec(shared_host_runner._list_host_processes_ps, side_effect=_shared_ps)
    bridge._host_ps_list_fn = ps_autospec

    def _normalize_state(root: Path) -> dict[str, Any]:
        raw = json.loads((root / shared_host_runner.HOST_TASK_STATE_FILENAME).read_text(encoding="utf-8"))
        raw.pop("updated_at", None)
        return raw

    try:
        # 1. Startup recovery parity
        b_rec = await bridge.recover_host_runner_state_on_startup()
        d_rec = await daemon_rt.start()
        assert daemon_rt.manager is not None
        daemon_rt.manager._host_ps_list_fn = ps_autospec
        assert b_rec == d_rec
        assert _normalize_state(bridge_root) == _normalize_state(daemon_root)

        # 2. Stale generation rejection parity
        stale_req = {
            "generation": 4,
            "run_id": "parity-stale",
            "job_key": "bbg-data-pull-asia",
            "host_mode": "run",
            "timeout": 15,
        }
        assert (
            await bridge.handle_data_task_host_run(stale_req)
            == await daemon_rt.manager.handle_data_task_host_run(stale_req)
        )

        # 3. Valid host-run execution parity
        valid_req = {
            "generation": 6,
            "run_id": "parity-ok-1",
            "job_key": "bbg-data-pull-asia",
            "host_mode": "run",
            "timeout": 15,
            "no_output_timeout": 15,
        }
        b_run = await bridge.handle_data_task_host_run(valid_req)
        d_run = await daemon_rt.manager.handle_data_task_host_run(valid_req)
        assert b_run == d_run
        assert b_run[0] == 200 and b_run[1]["ok"] is True
        assert _normalize_state(bridge_root) == _normalize_state(daemon_root)

        # 4. host-kill parity
        kill_req = {"generation": 9}
        b_kill = await bridge.handle_data_task_host_kill(kill_req)
        d_kill = await daemon_rt.manager.handle_data_task_host_kill(kill_req)
        assert b_kill == d_kill
        assert _normalize_state(bridge_root) == _normalize_state(daemon_root)

        # 5. Rejected unknown job parity
        bad_req = {
            "generation": 10,
            "run_id": "parity-unknown",
            "job_key": "nonexistent-host-job",
            "host_mode": "run",
            "timeout": 15,
        }
        assert (
            await bridge.handle_data_task_host_run(bad_req)
            == await daemon_rt.manager.handle_data_task_host_run(bad_req)
        )
        assert _normalize_state(bridge_root) == _normalize_state(daemon_root)

        # 6. Corrupt state -> fence_lost -> host-kill recovery parity
        for root in (bridge_root, daemon_root):
            (root / shared_host_runner.HOST_TASK_STATE_FILENAME).write_text("{corrupt", encoding="utf-8")

        b_rec2 = await bridge.recover_host_runner_state_on_startup()
        d_rec2 = await daemon_rt.manager.recover_host_runner_state_on_startup()
        assert b_rec2 == d_rec2
        assert b_rec2["fence_lost"] is True
        assert _normalize_state(bridge_root) == _normalize_state(daemon_root)

        fl_req = {
            "generation": 11,
            "run_id": "parity-fence-lost",
            "job_key": "bbg-data-pull-asia",
            "host_mode": "run",
            "timeout": 15,
        }
        assert (
            await bridge.handle_data_task_host_run(fl_req)
            == await daemon_rt.manager.handle_data_task_host_run(fl_req)
        )

        recover_kill = {"generation": 12}
        assert (
            await bridge.handle_data_task_host_kill(recover_kill)
            == await daemon_rt.manager.handle_data_task_host_kill(recover_kill)
        )
        assert _normalize_state(bridge_root) == _normalize_state(daemon_root)
        assert _normalize_state(daemon_root)["max_seen_generation"] == 12
        assert _normalize_state(daemon_root)["fence_lost"] is False
    finally:
        bridge.release_host_runner_owner_lock()
        await daemon_rt.close()


def test_launchagent_plist_template_and_atomic_render(tmp_path: Path) -> None:
    """LaunchAgent template renders atomically (`0644`) into a valid plist with literal absolute paths."""
    assert PLIST_TEMPLATE.is_file()
    raw_tpl = PLIST_TEMPLATE.read_text(encoding="utf-8")
    assert "com.dalton.host-task-daemon" in raw_tpl
    assert "8952" in raw_tpl

    fake_repo = tmp_path / "repo"
    fake_venv_py = fake_repo / ".venv" / "bin" / "python"
    fake_venv_py.parent.mkdir(parents=True, exist_ok=True)
    fake_venv_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_venv_py.chmod(0o755)

    fake_home = tmp_path / "home"
    fake_env = fake_home / ".config" / "dalton" / "host-task-daemon.env"
    fake_env.parent.mkdir(parents=True, exist_ok=True)
    custom_data_root = tmp_path / "custom-openclaw-data"
    fake_env.write_text(
        f"DALTON_HOST_TASK_ADMIN_TOKEN=test-token\n"
        f"DALTON_DATA_TASKS_DATA_ROOT={custom_data_root}\n",
        encoding="utf-8",
    )
    fake_logs = tmp_path / "logs"
    dest_plist = tmp_path / "out" / "com.dalton.host-task-daemon.plist"

    meta = daemon_mod.render_host_task_daemon_plist_atomic(
        template_path=PLIST_TEMPLATE,
        dest_path=dest_plist,
        repo_root=fake_repo,
        home_dir=fake_home,
        daemon_env_path=fake_env,
        logs_dir=fake_logs,
        create_logs_dir=True,
    )

    assert dest_plist.is_file()
    assert fake_logs.is_dir()
    assert stat.S_IMODE(dest_plist.stat().st_mode) == 0o644
    assert meta["label"] == "com.dalton.host-task-daemon"
    assert meta["data_root"] == str(custom_data_root)

    rendered_text = dest_plist.read_text(encoding="utf-8")
    assert "__" not in rendered_text
    parsed = plistlib.loads(rendered_text.encode("utf-8"))
    assert parsed["Label"] == "com.dalton.host-task-daemon"
    assert parsed["ProgramArguments"] == [
        str(fake_venv_py),
        str(fake_repo / "scripts" / "dalton" / "ops" / "prod" / "host_task_daemon.py"),
        "--env-file",
        str(fake_env),
    ]
    assert parsed["WorkingDirectory"] == str(fake_repo)
    env_vars = parsed["EnvironmentVariables"]
    assert env_vars["DALTON_HOST_PLATFORM"] == "macos"
    assert env_vars["DALTON_HOST_TASK_DAEMON_HOST"] == "127.0.0.1"
    assert env_vars["DALTON_HOST_TASK_DAEMON_PORT"] == "8952"
    assert env_vars["DALTON_HOST_TASK_DAEMON_ENV_FILE"] == str(fake_env)
    assert env_vars["DALTON_DATA_TASKS_DATA_ROOT"] == str(custom_data_root)
    assert parsed["RunAtLoad"] is True
    assert parsed["KeepAlive"] is True
    assert parsed["StandardOutPath"] == str(fake_logs / "dalton-host-task-daemon.log")
    assert parsed["StandardErrorPath"] == str(fake_logs / "dalton-host-task-daemon.err.log")

    # Also verify CLI --render-plist and --self-test without installing anything
    cli_plist = tmp_path / "cli-out" / "com.dalton.host-task-daemon.plist"
    rc_render = daemon_mod.main(
        [
            str(DAEMON_SCRIPT),
            "--render-plist",
            str(cli_plist),
            "--template",
            str(PLIST_TEMPLATE),
            "--repo-root",
            str(fake_repo),
            "--home-dir",
            str(fake_home),
            "--env-file",
            str(fake_env),
            "--logs-dir",
            str(fake_logs),
        ]
    )
    assert rc_render == 0
    assert cli_plist.is_file()
    assert plistlib.loads(cli_plist.read_bytes())["Label"] == "com.dalton.host-task-daemon"

    rc_self = daemon_mod.main([str(DAEMON_SCRIPT), "--self-test", "--data-root", str(custom_data_root)])
    assert rc_self == 0


@pytest.mark.asyncio
async def test_daemon_http_fail_closed_and_host_kill_endpoint(tmp_path: Path) -> None:
    """Admin token auth fails closed when unset; `POST /internal/data-tasks/host-kill` matches bridge contract."""
    data_root = tmp_path / "auth-data"
    data_root.mkdir(parents=True, exist_ok=True)

    # 1. Fail-closed when admin_token is empty
    cfg_empty = daemon_mod.HostTaskDaemonConfig(
        host="127.0.0.1",
        port=0,
        data_tasks_data_root=data_root,
        research_home=tmp_path / "research-home",
        repo_python=Path(sys.executable),
        admin_token="",
    )
    rt_empty = daemon_mod.HostTaskDaemonRuntime(cfg_empty)
    await rt_empty.start()
    try:
        code, body = await _drive_daemon_http(
            rt_empty,
            "POST",
            "/internal/data-tasks/host-kill",
            headers={"Authorization": "Bearer anything"},
            body={"generation": 1},
        )
        assert code == 401
        assert body["error"] == "Unauthorized"
    finally:
        await rt_empty.close()

    # 2. Valid admin token: host-kill succeeds and invalid drain timeout returns 400
    cfg_ok = daemon_mod.HostTaskDaemonConfig(
        host="127.0.0.1",
        port=0,
        data_tasks_data_root=data_root,
        research_home=tmp_path / "research-home",
        repo_python=Path(sys.executable),
        admin_token="valid-secret",
    )
    rt_ok = daemon_mod.HostTaskDaemonRuntime(cfg_ok)
    await rt_ok.start()
    try:
        headers = {"Authorization": "Bearer valid-secret"}
        kill_code, kill_body = await _drive_daemon_http(
            rt_ok,
            "POST",
            "/internal/data-tasks/host-kill",
            headers=headers,
            body={"generation": 7},
        )
        assert kill_code == 200
        assert kill_body["ok"] is True
        assert kill_body["confirmed"] is True
        assert kill_body["max_seen_generation"] == 7

        bad_to_code, bad_to_body = await _drive_daemon_http(
            rt_ok,
            "POST",
            "/internal/data-tasks/drain",
            headers=headers,
            body={"timeout": -1},
        )
        assert bad_to_code == 400
        assert "timeout" in bad_to_body["error"]

        drain_code, drain_body = await _drive_daemon_http(
            rt_ok,
            "POST",
            "/internal/data-tasks/drain?timeout=0",
            headers=headers,
        )
        assert drain_code == 200
        assert drain_body["ready_to_release_lock"] is True
        assert drain_body["state_synced"] is True
    finally:
        await rt_ok.close()


@pytest.mark.asyncio
async def test_host_task_subprocess_strips_dalton_host_task_admin_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`DALTON_HOST_TASK_ADMIN_TOKEN` is filtered out of host-task subprocess environments across both hops."""
    secret_val = "host-task-daemon-super-secret-token-98765"
    monkeypatch.setenv("DALTON_HOST_TASK_ADMIN_TOKEN", secret_val)

    assert "DALTON_HOST_TASK_ADMIN_TOKEN" in bridge_subprocess_env_mod.BRIDGE_TOKEN_ENV_KEYS
    filtered = bridge_subprocess_env_mod.build_host_task_subprocess_env(
        dict(os.environ),
        allowed_secrets={"DALTON_HOST_TASK_ADMIN_TOKEN": secret_val},
        plain_env={"DALTON_HOST_TASK_ADMIN_TOKEN": secret_val},
        extra_env={"DALTON_HOST_TASK_ADMIN_TOKEN": secret_val},
    )
    assert "DALTON_HOST_TASK_ADMIN_TOKEN" not in filtered

    data_root = tmp_path / "env-strip-data"
    data_root.mkdir(parents=True, exist_ok=True)
    probe_file = tmp_path / "child_env_probe.txt"
    _make_bbg_script(
        data_root,
        f'if [ "${{DALTON_HOST_TASK_ADMIN_TOKEN+x}}" = "x" ]; then\n'
        f'  printf "PRESENT\\n" > "{probe_file}"\n'
        f'else\n'
        f'  printf "ABSENT\\n" > "{probe_file}"\n'
        f'fi\n'
        f'echo \'{{"ok": true}}\'',
    )

    cfg = daemon_mod.HostTaskDaemonConfig(
        host="127.0.0.1",
        port=0,
        data_tasks_data_root=data_root,
        research_home=tmp_path / "research-home",
        repo_python=Path(sys.executable),
        admin_token=secret_val,
        host_task_sigterm_grace_s=0.1,
    )
    rt = daemon_mod.HostTaskDaemonRuntime(cfg)
    await rt.start()
    try:
        assert rt.manager is not None
        _attach_live_ps_autospec(rt.manager, monkeypatch)

        code, body = await rt.manager.handle_data_task_host_run(
            {
                "generation": 1,
                "run_id": "env-strip-run",
                "job_key": "bbg-data-pull-asia",
                "host_mode": "run",
                "timeout": 15,
                "no_output_timeout": 15,
            }
        )
        assert code == 200
        assert body["ok"] is True
        assert probe_file.read_text(encoding="utf-8").strip() == "ABSENT"
    finally:
        await rt.close()


@pytest.mark.asyncio
async def test_drain_deadline_covers_runner_mutex_acquisition_and_returns_drain_timeout(
    tmp_path: Path,
) -> None:
    """Drain deadline covers acquiring `_host_runner_lock` as well as waiting for active runs;
    exhausting budget while waiting on the lock returns `409 drain_timeout` with `ready_to_release_lock=False`.
    """
    data_root = tmp_path / "drain-lock-timeout-data"
    data_root.mkdir(parents=True, exist_ok=True)
    cfg = daemon_mod.HostTaskDaemonConfig(
        host="127.0.0.1",
        port=0,
        data_tasks_data_root=data_root,
        research_home=tmp_path / "research-home",
        repo_python=Path(sys.executable),
        admin_token="drain-lock-secret",
    )
    rt = daemon_mod.HostTaskDaemonRuntime(cfg)
    await rt.start()
    try:
        assert rt.manager is not None
        mgr = rt.manager

        lock_acquired = asyncio.Event()
        release_lock = asyncio.Event()

        async def _hold_runner_lock() -> None:
            async with mgr._host_runner_lock:
                lock_acquired.set()
                await release_lock.wait()

        holder_task = asyncio.create_task(_hold_runner_lock())
        await lock_acquired.wait()

        try:
            # 1. Positive timeout exhausted while waiting for `_host_runner_lock`
            t0 = time.monotonic()
            code, body = await mgr.drain_and_sync(timeout_s=0.04, poll_interval_s=0.01)
            elapsed = time.monotonic() - t0
            assert code == 409
            assert body["ok"] is False
            assert body["status"] == "drain_timeout"
            assert body["error"] == "drain_timeout"
            assert body["timed_out"] is True
            assert body["draining"] is True
            assert body["ready_to_release_lock"] is False
            assert body["ready_for_handoff"] is False
            assert body["state_synced"] is False
            assert elapsed < 0.25

            # 2. Zero timeout while lock is held also fails fast without blocking
            t1 = time.monotonic()
            z_code, z_body = await mgr.drain_and_sync(timeout_s=0.0, poll_interval_s=0.01)
            z_elapsed = time.monotonic() - t1
            assert z_code == 409
            assert z_body["status"] == "drain_timeout"
            assert z_body["ready_to_release_lock"] is False
            assert z_body["state_synced"] is False
            assert z_elapsed < 0.15
        finally:
            release_lock.set()
            await holder_task

        # 3. Once lock is released and no runs are active, drain succeeds and fsyncs state
        ok_code, ok_body = await mgr.drain_and_sync(timeout_s=1.0, poll_interval_s=0.01)
        assert ok_code == 200
        assert ok_body["ok"] is True
        assert ok_body["status"] == "drained"
        assert ok_body["ready_to_release_lock"] is True
        assert ok_body["state_synced"] is True
    finally:
        await rt.close()


async def _drive_bridge_http(
    bridge: bridge_mod.ResearchDataBridge,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Feed one HTTP/1.1 request through `bridge_mod._handle_client` via StreamReader + autospecced StreamWriter."""
    if body is None:
        body_bytes = b""
    elif isinstance(body, str):
        body_bytes = body.encode("utf-8")
    else:
        body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req_headers = {
        "Host": "127.0.0.1:8960",
        "Connection": "close",
        "Content-Length": str(len(body_bytes)),
    }
    if body is not None:
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    lines = [f"{method.upper()} {path} HTTP/1.1"]
    for hk, hv in req_headers.items():
        lines.append(f"{hk}: {hv}")
    raw_req = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body_bytes

    reader = asyncio.StreamReader()
    reader.feed_data(raw_req)
    reader.feed_eof()
    writer = create_autospec(asyncio.StreamWriter, instance=True)
    await bridge_mod._handle_client(bridge, reader, writer)
    written = b"".join(call.args[0] for call in writer.write.call_args_list)
    status_line = written.split(b"\r\n", 1)[0].decode("utf-8")
    status_code = int(status_line.split(" ")[1])
    resp_body = written.split(b"\r\n\r\n", 1)[1]
    return status_code, json.loads(resp_body.decode("utf-8"))


@pytest.mark.asyncio
async def test_bridge_owner_lock_blocks_daemon_startup_until_bridge_closes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When legacy bridge acquires `.dalton-host-runner.owner.lock`, daemon startup raises HostRunnerLockBusyError."""
    monkeypatch.delenv("DALTON_HOST_RUNNER_URL", raising=False)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")

    data_root = tmp_path / "shared-data"
    data_root.mkdir(parents=True, exist_ok=True)

    b_cfg = bridge_mod.BridgeConfig()
    b_cfg.admin_token = "bridge-admin-tok"
    b_cfg.token = "bridge-mcp-tok"
    b_cfg.data_tasks_data_root = data_root
    b_cfg.research_home = tmp_path / "research-home"
    b_cfg.host_runner_url = ""
    bridge = bridge_mod.ResearchDataBridge(b_cfg)

    try:
        rec = await bridge.initialize_host_runner_on_startup()
        assert rec["owner_lock_held"] is True
        assert bridge._host_runner_owner_lock is not None
        assert bridge._host_runner_owner_lock.is_held is True

        # Daemon must fail fast with HostRunnerLockBusyError before constructing HostTaskManager
        manager_factory = create_autospec(daemon_mod.HostTaskManager)
        d_cfg = daemon_mod.HostTaskDaemonConfig(
            host="127.0.0.1",
            port=0,
            data_tasks_data_root=data_root,
            research_home=tmp_path / "research-home",
            repo_python=Path(sys.executable),
            admin_token="daemon-admin-tok",
            lock_timeout_s=0.0,
        )
        daemon_rt = daemon_mod.HostTaskDaemonRuntime(d_cfg, manager_factory=manager_factory)
        with pytest.raises(daemon_mod.HostRunnerLockBusyError) as exc_info:
            await daemon_rt.start()

        assert "com.dalton.researchdata-bridge" in str(exc_info.value)
        assert manager_factory.call_count == 0
        assert daemon_rt.owner_lock_held is False
    finally:
        await bridge.close()

    assert bridge._host_runner_owner_lock is None
    # Once bridge closes and releases the lock, daemon acquires it cleanly
    d_cfg_after = daemon_mod.HostTaskDaemonConfig(
        host="127.0.0.1",
        port=0,
        data_tasks_data_root=data_root,
        research_home=tmp_path / "research-home",
        repo_python=Path(sys.executable),
        admin_token="daemon-admin-tok",
        lock_timeout_s=0.0,
    )
    daemon_after = daemon_mod.HostTaskDaemonRuntime(d_cfg_after)
    try:
        await daemon_after.start()
        assert daemon_after.owner_lock_held is True
    finally:
        await daemon_after.close()


@pytest.mark.asyncio
async def test_bridge_stays_alive_when_daemon_holds_lock_and_returns_503_for_data_tasks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When `:8952` holds `.dalton-host-runner.owner.lock`, bridge skips recovery without exiting,
    returns `503 owner_lock_not_held` on `/internal/data-tasks/*`, and keeps `/feishu/*` working.
    """
    monkeypatch.delenv("DALTON_HOST_RUNNER_URL", raising=False)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")

    data_root = tmp_path / "contended-data"
    data_root.mkdir(parents=True, exist_ok=True)
    state_file = data_root / shared_host_runner.HOST_TASK_STATE_FILENAME
    corrupt_content = "{untouched-while-daemon-holds-lock"
    state_file.write_text(corrupt_content, encoding="utf-8")

    holder_proc, _holder_pid = _spawn_real_lock_holder(
        data_root,
        service_name="com.dalton.host-task-daemon",
    )
    try:
        b_cfg = bridge_mod.BridgeConfig()
        b_cfg.admin_token = "bridge-admin-tok"
        b_cfg.token = "bridge-mcp-tok"
        b_cfg.data_tasks_data_root = data_root
        b_cfg.research_home = tmp_path / "research-home"
        b_cfg.host_runner_url = ""
        bridge = bridge_mod.ResearchDataBridge(b_cfg)

        recover_spy = create_autospec(bridge.recover_host_runner_state_on_startup)
        monkeypatch.setattr(bridge, "recover_host_runner_state_on_startup", recover_spy)
        feishu_spy = create_autospec(
            bridge.handle_feishu_bot_info,
            return_value=(200, {"ok": True, "bot_name": "Everflow"}),
        )
        monkeypatch.setattr(bridge, "handle_feishu_bot_info", feishu_spy)

        res = await bridge.initialize_host_runner_on_startup()
        assert res["skipped"] is True
        assert res["reason"] == "owner_lock_not_held"
        assert res["owner_lock_held"] is False
        assert recover_spy.call_count == 0
        # State file must not have been read/archived/mutated by bridge
        assert state_file.read_text(encoding="utf-8") == corrupt_content

        admin_hdrs = {"Authorization": "Bearer bridge-admin-tok"}
        run_code, run_body = await _drive_bridge_http(
            bridge,
            "POST",
            "/internal/data-tasks/host-run",
            headers=admin_hdrs,
            body={"generation": 1, "run_id": "r1", "job_key": "bbg-data-pull-asia"},
        )
        assert run_code == 503
        assert run_body == {"ok": False, "error": "owner_lock_not_held"}

        kill_code, kill_body = await _drive_bridge_http(
            bridge,
            "POST",
            "/internal/data-tasks/host-kill",
            headers=admin_hdrs,
            body={"generation": 2},
        )
        assert kill_code == 503
        assert kill_body == {"ok": False, "error": "owner_lock_not_held"}

        feishu_code, feishu_body = await _drive_bridge_http(
            bridge,
            "POST",
            "/feishu/bot-info",
            headers=admin_hdrs,
            body={},
        )
        assert feishu_code == 200
        assert feishu_body == {"ok": True, "bot_name": "Everflow"}
    finally:
        if holder_proc.stdin is not None:
            holder_proc.stdin.close()
        holder_proc.wait(timeout=10)


@pytest.mark.asyncio
async def test_bridge_yields_host_tasks_when_host_runner_url_targets_daemon(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When `DALTON_HOST_RUNNER_URL` is non-empty, bridge skips lock & recovery and returns
    `503 host_tasks_migrated_to_daemon` (unified rule with backend; even `:8960` counts as set),
    while unset/empty keeps built-in host tasks active.
    """
    data_root = tmp_path / "yield-data"
    data_root.mkdir(parents=True, exist_ok=True)
    state_file = data_root / shared_host_runner.HOST_TASK_STATE_FILENAME
    corrupt_content = "{untouched-when-migrated-to-daemon"
    state_file.write_text(corrupt_content, encoding="utf-8")

    monkeypatch.setenv("DALTON_HOST_RUNNER_URL", "http://host.docker.internal:8952")

    b_cfg = bridge_mod.BridgeConfig()
    b_cfg.admin_token = "bridge-admin-tok"
    b_cfg.token = "bridge-mcp-tok"
    b_cfg.data_tasks_data_root = data_root
    b_cfg.research_home = tmp_path / "research-home"
    bridge = bridge_mod.ResearchDataBridge(b_cfg)

    recover_spy = create_autospec(bridge.recover_host_runner_state_on_startup)
    monkeypatch.setattr(bridge, "recover_host_runner_state_on_startup", recover_spy)
    feishu_spy = create_autospec(
        bridge.handle_feishu_bot_info,
        return_value=(200, {"ok": True, "bot_name": "Everflow"}),
    )
    monkeypatch.setattr(bridge, "handle_feishu_bot_info", feishu_spy)

    res = await bridge.initialize_host_runner_on_startup()
    assert res["skipped"] is True
    assert res["reason"] == "host_tasks_migrated_to_daemon"
    assert res["owner_lock_held"] is False
    assert bridge._host_runner_owner_lock is None
    assert recover_spy.call_count == 0
    assert state_file.read_text(encoding="utf-8") == corrupt_content

    admin_hdrs = {"Authorization": "Bearer bridge-admin-tok"}
    for route in ("/internal/data-tasks/host-run", "/internal/data-tasks/host-kill"):
        code, body = await _drive_bridge_http(
            bridge,
            "POST",
            route,
            headers=admin_hdrs,
            body={"generation": 1},
        )
        assert code == 503
        assert body == {"ok": False, "error": "host_tasks_migrated_to_daemon"}

    feishu_code, feishu_body = await _drive_bridge_http(
        bridge,
        "POST",
        "/feishu/bot-info",
        headers=admin_hdrs,
        body={},
    )
    assert feishu_code == 200
    assert feishu_body == {"ok": True, "bot_name": "Everflow"}

    # Because bridge yielded without acquiring the lock, daemon acquires it immediately
    state_file.write_text(
        json.dumps({"fence_lost": False, "max_seen_generation": 2, "pgids": [], "active_runs": []}),
        encoding="utf-8",
    )
    d_cfg = daemon_mod.HostTaskDaemonConfig(
        host="127.0.0.1",
        port=0,
        data_tasks_data_root=data_root,
        research_home=tmp_path / "research-home",
        repo_python=Path(sys.executable),
        admin_token="daemon-admin-tok",
        lock_timeout_s=0.0,
    )
    daemon_rt = daemon_mod.HostTaskDaemonRuntime(d_cfg)
    try:
        await daemon_rt.start()
        assert daemon_rt.owner_lock_held is True
    finally:
        bridge.release_host_runner_owner_lock()
        await daemon_rt.close()

    # Unified rule: any non-empty DALTON_HOST_RUNNER_URL (even :8960) yields to daemon
    monkeypatch.setenv("DALTON_HOST_RUNNER_URL", "http://127.0.0.1:8960")
    b_cfg_8960 = bridge_mod.BridgeConfig()
    b_cfg_8960.admin_token = "bridge-admin-tok"
    b_cfg_8960.token = "bridge-mcp-tok"
    b_cfg_8960.data_tasks_data_root = data_root
    b_cfg_8960.research_home = tmp_path / "research-home"
    bridge_8960 = bridge_mod.ResearchDataBridge(b_cfg_8960)
    assert bridge_8960.is_host_tasks_migrated_to_daemon() is True
    rec_8960 = await bridge_8960.initialize_host_runner_on_startup()
    assert rec_8960["skipped"] is True
    assert rec_8960["reason"] == "host_tasks_migrated_to_daemon"
    assert rec_8960["owner_lock_held"] is False

    # Unset/empty DALTON_HOST_RUNNER_URL keeps built-in host tasks active and acquires the lock
    monkeypatch.setenv("DALTON_HOST_RUNNER_URL", "")
    b_cfg_empty = bridge_mod.BridgeConfig()
    b_cfg_empty.admin_token = "bridge-admin-tok"
    b_cfg_empty.token = "bridge-mcp-tok"
    b_cfg_empty.data_tasks_data_root = data_root
    b_cfg_empty.research_home = tmp_path / "research-home"
    bridge_empty = bridge_mod.ResearchDataBridge(b_cfg_empty)
    try:
        assert bridge_empty.is_host_tasks_migrated_to_daemon() is False
        rec_empty = await bridge_empty.initialize_host_runner_on_startup()
        assert rec_empty["owner_lock_held"] is True
        assert bridge_empty.host_tasks_unavailable_response() is None
    finally:
        await bridge_empty.close()


@pytest.mark.asyncio
async def test_bridge_repo_env_host_runner_url_wins_over_service_env_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repo `.env` (`DALTON_REPO_ENV_FILE`) decides cutover; `researchdata-bridge.env` cannot override it."""
    data_root = tmp_path / "env-precedence-data"
    data_root.mkdir(parents=True, exist_ok=True)
    repo_env = tmp_path / "repo.env"
    service_env = tmp_path / "researchdata-bridge.env"

    monkeypatch.delenv("DALTON_HOST_RUNNER_URL", raising=False)
    monkeypatch.delenv("DALTON_DOTENV_PATH", raising=False)
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    monkeypatch.setenv("DALTON_REPO_ENV_FILE", str(repo_env))
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(service_env))

    # Case 1: repo .env sets daemon URL, service env file has stale/empty value -> bridge STILL yields
    repo_env.write_text("DALTON_HOST_RUNNER_URL=http://host.docker.internal:8952\n", encoding="utf-8")
    for svc_val in ("", "http://127.0.0.1:8960"):
        service_env.write_text(
            f"DALTON_BRIDGE_TOKEN=svc-mcp-tok\n"
            f"DALTON_BRIDGE_ADMIN_TOKEN=svc-admin-tok\n"
            f"DALTON_HOST_RUNNER_URL={svc_val}\n",
            encoding="utf-8",
        )
        cfg = bridge_mod.BridgeConfig()
        cfg.data_tasks_data_root = data_root
        cfg.research_home = tmp_path / "research-home"
        # Service env file must not pollute os.environ with DALTON_HOST_RUNNER_URL
        assert "DALTON_HOST_RUNNER_URL" not in os.environ
        assert cfg.host_runner_url == "http://host.docker.internal:8952"

        bridge = bridge_mod.ResearchDataBridge(cfg)
        assert bridge.is_host_tasks_migrated_to_daemon() is True
        rec = await bridge.initialize_host_runner_on_startup()
        assert rec["skipped"] is True
        assert rec["reason"] == "host_tasks_migrated_to_daemon"
        assert rec["owner_lock_held"] is False
        code, payload = await _drive_bridge_http(
            bridge,
            "POST",
            "/internal/data-tasks/host-run",
            headers={"Authorization": "Bearer svc-admin-tok"},
            body={"generation": 1},
        )
        assert code == 503
        assert payload == {"ok": False, "error": "host_tasks_migrated_to_daemon"}

    # Case 2: repo .env does NOT set DALTON_HOST_RUNNER_URL, service env has stale daemon URL -> bridge stays owner
    repo_env.write_text("DALTON_HOST_RUNNER_URL=\n", encoding="utf-8")
    service_env.write_text(
        "DALTON_BRIDGE_TOKEN=svc-mcp-tok\n"
        "DALTON_BRIDGE_ADMIN_TOKEN=svc-admin-tok\n"
        "DALTON_HOST_RUNNER_URL=http://host.docker.internal:8952\n",
        encoding="utf-8",
    )
    cfg_stay = bridge_mod.BridgeConfig()
    cfg_stay.data_tasks_data_root = data_root
    cfg_stay.research_home = tmp_path / "research-home"
    assert "DALTON_HOST_RUNNER_URL" not in os.environ
    assert cfg_stay.host_runner_url == ""
    bridge_stay = bridge_mod.ResearchDataBridge(cfg_stay)
    try:
        assert bridge_stay.is_host_tasks_migrated_to_daemon() is False
        rec_stay = await bridge_stay.initialize_host_runner_on_startup()
        assert rec_stay["owner_lock_held"] is True
    finally:
        await bridge_stay.close()


@pytest.mark.asyncio
async def test_bridge_owner_lock_permission_error_returns_503_and_keeps_channels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Any lock acquisition failure (e.g. PermissionError / EIO) disables host tasks (503),
    skips recovery, and keeps channel routes (`/feishu/*`) working; unheld lock also returns 503.
    """
    monkeypatch.delenv("DALTON_HOST_RUNNER_URL", raising=False)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")

    data_root = tmp_path / "perm-err-data"
    data_root.mkdir(parents=True, exist_ok=True)
    state_file = data_root / shared_host_runner.HOST_TASK_STATE_FILENAME
    corrupt_content = "{untouched-on-permission-error"
    state_file.write_text(corrupt_content, encoding="utf-8")

    b_cfg = bridge_mod.BridgeConfig()
    b_cfg.admin_token = "bridge-admin-tok"
    b_cfg.token = "bridge-mcp-tok"
    b_cfg.data_tasks_data_root = data_root
    b_cfg.research_home = tmp_path / "research-home"
    b_cfg.host_runner_url = ""
    bridge = bridge_mod.ResearchDataBridge(b_cfg)

    admin_hdrs = {"Authorization": "Bearer bridge-admin-tok"}

    # Even before startup init (lock never acquired), HTTP /internal/data-tasks/* returns 503
    pre_code, pre_body = await _drive_bridge_http(
        bridge,
        "POST",
        "/internal/data-tasks/host-run",
        headers=admin_hdrs,
        body={"generation": 1},
    )
    assert pre_code == 503
    assert pre_body == {"ok": False, "error": "owner_lock_not_held"}

    # Simulate PermissionError during HostRunnerOwnerLock.acquire
    monkeypatch.setattr(
        bridge_mod.HostRunnerOwnerLock,
        "acquire",
        create_autospec(
            bridge_mod.HostRunnerOwnerLock.acquire,
            side_effect=PermissionError("Operation not permitted"),
        ),
    )
    recover_spy = create_autospec(bridge.recover_host_runner_state_on_startup)
    monkeypatch.setattr(bridge, "recover_host_runner_state_on_startup", recover_spy)
    feishu_spy = create_autospec(
        bridge.handle_feishu_bot_info,
        return_value=(200, {"ok": True, "bot_name": "Everflow"}),
    )
    monkeypatch.setattr(bridge, "handle_feishu_bot_info", feishu_spy)

    res = await bridge.initialize_host_runner_on_startup()
    assert res["skipped"] is True
    assert res["reason"] == "owner_lock_not_held"
    assert res["owner_lock_held"] is False
    assert bridge._host_runner_disabled_reason == "owner_lock_not_held"
    assert recover_spy.call_count == 0
    assert state_file.read_text(encoding="utf-8") == corrupt_content

    for route in ("/internal/data-tasks/host-run", "/internal/data-tasks/host-kill"):
        code, body = await _drive_bridge_http(
            bridge,
            "POST",
            route,
            headers=admin_hdrs,
            body={"generation": 2},
        )
        assert code == 503
        assert body == {"ok": False, "error": "owner_lock_not_held"}

    feishu_code, feishu_body = await _drive_bridge_http(
        bridge,
        "POST",
        "/feishu/bot-info",
        headers=admin_hdrs,
        body={},
    )
    assert feishu_code == 200
    assert feishu_body == {"ok": True, "bot_name": "Everflow"}


@pytest.mark.asyncio
async def test_bridge_close_waits_for_inflight_host_task_before_releasing_owner_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`bridge.close()` stops new host tasks, waits for in-flight run & state write to finish
    before releasing `.dalton-host-runner.owner.lock`, and logs a warning before releasing on timeout.
    """
    monkeypatch.delenv("DALTON_HOST_RUNNER_URL", raising=False)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")

    data_root = tmp_path / "close-drain-data"
    data_root.mkdir(parents=True, exist_ok=True)
    started_flag = tmp_path / "bridge-inflight-started.flag"
    release_flag = tmp_path / "bridge-inflight-release.flag"
    _make_bbg_script(
        data_root,
        f'touch "{started_flag}"\n'
        f'while [ ! -f "{release_flag}" ]; do sleep 0.05; done\n'
        'echo \'{"ok": true, "finished": true}\'',
    )

    b_cfg = bridge_mod.BridgeConfig()
    b_cfg.admin_token = "bridge-admin-tok"
    b_cfg.token = "bridge-mcp-tok"
    b_cfg.data_tasks_data_root = data_root
    b_cfg.research_home = tmp_path / "research-home"
    b_cfg.repo_python = Path(sys.executable)
    b_cfg.host_task_sigterm_grace_s = 0.2
    b_cfg.host_task_close_drain_timeout_s = 10.0
    b_cfg.host_runner_url = ""
    bridge = bridge_mod.ResearchDataBridge(b_cfg)
    _attach_live_ps_autospec(bridge, monkeypatch)

    init_res = await bridge.initialize_host_runner_on_startup()
    assert init_res["owner_lock_held"] is True

    admin_hdrs = {"Authorization": "Bearer bridge-admin-tok"}
    run_task = asyncio.create_task(
        _drive_bridge_http(
            bridge,
            "POST",
            "/internal/data-tasks/host-run",
            headers=admin_hdrs,
            body={
                "generation": 10,
                "run_id": "bridge-close-drain-1",
                "job_key": "bbg-data-pull-asia",
                "host_mode": "run",
                "timeout": 20,
                "no_output_timeout": 20,
            },
        )
    )
    deadline = asyncio.get_running_loop().time() + 10.0
    while not started_flag.exists():
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.05)

    # Start bridge.close() while host task is still running
    close_task = asyncio.create_task(bridge.close())
    await asyncio.sleep(0.15)
    assert not close_task.done(), "bridge.close() must wait for in-flight host task before releasing lock"
    assert bridge.has_host_runner_owner_lock() is True

    # New host tasks are rejected immediately while closing
    rej_code, rej_body = await _drive_bridge_http(
        bridge,
        "POST",
        "/internal/data-tasks/host-run",
        headers=admin_hdrs,
        body={"generation": 11, "run_id": "rejected-during-close", "job_key": "bbg-data-pull-asia"},
    )
    assert rej_code == 503
    assert rej_body["error"] == "service_draining"

    # Contending daemon lock probe must still see the lock held while in-flight task runs
    probe_lock = shared_host_runner.HostRunnerOwnerLock(
        data_root,
        service_name="com.dalton.host-task-daemon",
    )
    with pytest.raises(shared_host_runner.HostRunnerLockBusyError):
        probe_lock.acquire(timeout_s=0.0)

    # Let in-flight task complete -> state file flushed -> close() finishes and releases lock
    release_flag.write_text("go\n", encoding="utf-8")
    run_code, run_body = await asyncio.wait_for(run_task, timeout=10.0)
    assert run_code == 200
    assert run_body["ok"] is True
    assert run_body["exit_confirmed"] is True

    await asyncio.wait_for(close_task, timeout=10.0)
    assert bridge.has_host_runner_owner_lock() is False

    persisted = json.loads(
        (data_root / shared_host_runner.HOST_TASK_STATE_FILENAME).read_text(encoding="utf-8")
    )
    assert persisted["max_seen_generation"] == 10
    assert persisted["active_runs"] == []

    # Now daemon acquires the lock cleanly
    probe_lock.acquire(timeout_s=0.0)
    probe_lock.release()

    # Timeout case: when close drain budget expires, bridge logs a warning and still releases lock
    b_cfg_to = bridge_mod.BridgeConfig()
    b_cfg_to.admin_token = "bridge-admin-tok"
    b_cfg_to.token = "bridge-mcp-tok"
    b_cfg_to.data_tasks_data_root = data_root
    b_cfg_to.research_home = tmp_path / "research-home"
    b_cfg_to.host_task_close_drain_timeout_s = 0.08
    b_cfg_to.host_runner_url = ""
    bridge_to = bridge_mod.ResearchDataBridge(b_cfg_to)
    await bridge_to.initialize_host_runner_on_startup()
    assert bridge_to.has_host_runner_owner_lock() is True
    bridge_to._host_inflight_runs = 1

    with caplog.at_level("WARNING"):
        await asyncio.wait_for(bridge_to.close(), timeout=5.0)
    assert bridge_to.has_host_runner_owner_lock() is False
    assert any("Timed out" in rec.getMessage() and "owner lock" in rec.getMessage() for rec in caplog.records)
    probe_lock.acquire(timeout_s=0.0)
    probe_lock.release()


@pytest.mark.asyncio
async def test_bridge_late_cleanup_after_timeout_unlock_does_not_overwrite_daemon_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """After close() times out and releases the owner lock, a late in-flight host-run's `finally`
    (and any post-handoff state write) must skip writing `.dalton-host-runner-state.json` and
    preserve the generation written by the daemon.
    """
    monkeypatch.delenv("DALTON_HOST_RUNNER_URL", raising=False)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")

    data_root = tmp_path / "late-cleanup-data"
    data_root.mkdir(parents=True, exist_ok=True)
    started_flag = tmp_path / "late-run-started.flag"
    release_flag = tmp_path / "late-run-release.flag"
    _make_bbg_script(
        data_root,
        f'touch "{started_flag}"\n'
        f'while [ ! -f "{release_flag}" ]; do sleep 0.05; done\n'
        'echo \'{"ok": true, "late": true}\'',
    )

    b_cfg = bridge_mod.BridgeConfig()
    b_cfg.admin_token = "bridge-admin-tok"
    b_cfg.token = "bridge-mcp-tok"
    b_cfg.data_tasks_data_root = data_root
    b_cfg.research_home = tmp_path / "research-home"
    b_cfg.repo_python = Path(sys.executable)
    b_cfg.host_task_sigterm_grace_s = 0.2
    b_cfg.host_task_close_drain_timeout_s = 0.08
    b_cfg.host_runner_url = ""
    bridge = bridge_mod.ResearchDataBridge(b_cfg)
    _attach_live_ps_autospec(bridge, monkeypatch)

    init_res = await bridge.initialize_host_runner_on_startup()
    assert init_res["owner_lock_held"] is True

    # Start a real host-run at generation=10 via HTTP
    run_task = asyncio.create_task(
        _drive_bridge_http(
            bridge,
            "POST",
            "/internal/data-tasks/host-run",
            headers={"Authorization": "Bearer bridge-admin-tok"},
            body={
                "generation": 10,
                "run_id": "late-cleanup-run",
                "job_key": "bbg-data-pull-asia",
                "host_mode": "run",
                "timeout": 20,
                "no_output_timeout": 20,
            },
        )
    )
    deadline = asyncio.get_running_loop().time() + 10.0
    while not started_flag.exists():
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.05)

    # Bridge close times out and releases the lock while the request is still running
    await asyncio.wait_for(bridge.close(), timeout=5.0)
    assert bridge.has_host_runner_owner_lock() is False
    assert bridge._host_runner_ownership_handed_off is True

    # Daemon takes over the lock and advances max_seen_generation to 42 on disk
    d_cfg = daemon_mod.HostTaskDaemonConfig(
        host="127.0.0.1",
        port=0,
        data_tasks_data_root=data_root,
        research_home=tmp_path / "research-home",
        repo_python=Path(sys.executable),
        admin_token="daemon-admin-tok",
        host_task_sigterm_grace_s=0.1,
        lock_timeout_s=0.0,
    )
    daemon_rt = daemon_mod.HostTaskDaemonRuntime(d_cfg)
    try:
        # Hold the lock and bump generation via daemon's host-kill without killing our waiting script yet
        # (use an empty ps view on daemon startup so the bridge's late run finishes via release_flag after daemon writes gen=42)
        def _mgr_factory(runner_cfg: daemon_mod.HostRunnerConfig) -> daemon_mod.HostTaskManager:
            mgr = daemon_mod.HostTaskManager(runner_cfg)
            mgr._host_ps_list_fn = create_autospec(
                shared_host_runner._list_host_processes_ps,
                return_value=[],
            )
            return mgr

        daemon_rt = daemon_mod.HostTaskDaemonRuntime(d_cfg, manager_factory=_mgr_factory)
        await daemon_rt.start()
        assert daemon_rt.owner_lock_held is True
        assert daemon_rt.manager is not None
        kill_code, kill_body = await daemon_rt.manager.handle_data_task_host_kill({"generation": 42})
        assert kill_code == 200
        assert kill_body["max_seen_generation"] == 42

        state_file = data_root / shared_host_runner.HOST_TASK_STATE_FILENAME
        assert json.loads(state_file.read_text(encoding="utf-8"))["max_seen_generation"] == 42

        # Now let the bridge's late in-flight request finish and run its `finally` cleanup
        with caplog.at_level("WARNING"):
            release_flag.write_text("finish\n", encoding="utf-8")
            late_code, _late_body = await asyncio.wait_for(run_task, timeout=10.0)
            assert late_code == 200
            # Direct post-handoff state write attempt must also be skipped
            bridge._write_host_runner_state_file_sync(max_seen_generation=11)

        # Daemon's generation=42 MUST NOT have been overwritten by bridge's stale generation=10/11
        after_state = json.loads(state_file.read_text(encoding="utf-8"))
        assert after_state["max_seen_generation"] == 42
        assert any(
            "Skipping host runner state file write" in rec.getMessage()
            for rec in caplog.records
        )
    finally:
        release_flag.write_text("cleanup\n", encoding="utf-8")
        if not run_task.done():
            await asyncio.wait_for(run_task, timeout=10.0)
        await daemon_rt.close()


def test_bridge_and_backend_share_config_env_var_expansion_for_host_runner_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both bridge and backend resolve `DALTON_HOST_RUNNER_URL=${RUNNER_URL}` identically via
    `src.dalton.config_env`, and service env files (`researchdata-bridge.env`) never override or inject vars.
    """
    from src.dalton import config_env as dalton_config_env
    from src.dalton import settings as dalton_settings

    repo_env = tmp_path / "repo.env"
    service_env = tmp_path / "researchdata-bridge.env"

    monkeypatch.delenv("DALTON_HOST_RUNNER_URL", raising=False)
    # BridgeConfig() exports RUNNER_URL from the service env file; setenv first so teardown removes it.
    monkeypatch.setenv("RUNNER_URL", "")
    monkeypatch.delenv("RUNNER_URL")
    monkeypatch.delenv("DALTON_DOTENV_PATH", raising=False)
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    monkeypatch.setenv("DALTON_REPO_ENV_FILE", str(repo_env))
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(service_env))

    # Case 1: RUNNER_URL defined in repo .env -> ${RUNNER_URL} expands on both backend and bridge
    repo_env.write_text(
        "RUNNER_URL=http://host.docker.internal:8952\n"
        "DALTON_HOST_RUNNER_URL=${RUNNER_URL}\n",
        encoding="utf-8",
    )
    service_env.write_text(
        "DALTON_BRIDGE_TOKEN=svc-tok\n"
        "DALTON_BRIDGE_ADMIN_TOKEN=svc-admin\n"
        "RUNNER_URL=\n"
        "DALTON_HOST_RUNNER_URL=\n",
        encoding="utf-8",
    )
    backend_env_1: dict[str, str] = dict(os.environ)
    dalton_config_env.load_shared_dotenv(repo_env, environ=backend_env_1)
    backend_migrated_1 = dalton_settings.has_explicit_host_runner_url(backend_env_1)

    cfg_1 = bridge_mod.BridgeConfig()
    bridge_1 = bridge_mod.ResearchDataBridge(cfg_1)
    assert backend_env_1["DALTON_HOST_RUNNER_URL"] == "http://host.docker.internal:8952"
    assert cfg_1.host_runner_url == "http://host.docker.internal:8952"
    assert backend_migrated_1 is True
    assert bridge_1.is_host_tasks_migrated_to_daemon() is backend_migrated_1

    # Case 2: RUNNER_URL unset in process & repo .env, but set in researchdata-bridge.env -> both False
    monkeypatch.delenv("RUNNER_URL", raising=False)
    monkeypatch.delenv("DALTON_HOST_RUNNER_URL", raising=False)
    repo_env.write_text("DALTON_HOST_RUNNER_URL=${RUNNER_URL}\n", encoding="utf-8")
    service_env.write_text(
        "DALTON_BRIDGE_TOKEN=svc-tok\n"
        "DALTON_BRIDGE_ADMIN_TOKEN=svc-admin\n"
        "RUNNER_URL=http://127.0.0.1:8952\n"
        "DALTON_HOST_RUNNER_URL=http://127.0.0.1:8952\n",
        encoding="utf-8",
    )
    backend_env_2: dict[str, str] = dict(os.environ)
    dalton_config_env.load_shared_dotenv(repo_env, environ=backend_env_2)
    backend_migrated_2 = dalton_settings.has_explicit_host_runner_url(backend_env_2)

    cfg_2 = bridge_mod.BridgeConfig()
    bridge_2 = bridge_mod.ResearchDataBridge(cfg_2)
    assert backend_migrated_2 is False
    assert cfg_2.host_runner_url == ""
    assert bridge_2.is_host_tasks_migrated_to_daemon() is backend_migrated_2
    assert "DALTON_HOST_RUNNER_URL" not in os.environ

    # Case 3: RUNNER_URL set in process env -> ${RUNNER_URL} expands identically on both sides
    monkeypatch.setenv("RUNNER_URL", "http://127.0.0.1:8952")
    monkeypatch.delenv("DALTON_HOST_RUNNER_URL", raising=False)
    backend_env_3: dict[str, str] = dict(os.environ)
    dalton_config_env.load_shared_dotenv(repo_env, environ=backend_env_3)
    backend_migrated_3 = dalton_settings.has_explicit_host_runner_url(backend_env_3)

    cfg_3 = bridge_mod.BridgeConfig()
    bridge_3 = bridge_mod.ResearchDataBridge(cfg_3)
    assert backend_env_3["DALTON_HOST_RUNNER_URL"] == "http://127.0.0.1:8952"
    assert cfg_3.host_runner_url == "http://127.0.0.1:8952"
    assert backend_migrated_3 is True
    assert bridge_3.is_host_tasks_migrated_to_daemon() is backend_migrated_3


@pytest.mark.asyncio
async def test_bridge_close_releases_host_runner_lock_before_alphaengine_drain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`bridge.close()` drains and releases the host-runner owner lock BEFORE AlphaEngine drain begins."""
    monkeypatch.delenv("DALTON_HOST_RUNNER_URL", raising=False)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")

    data_root = tmp_path / "close-order-data"
    data_root.mkdir(parents=True, exist_ok=True)
    b_cfg = bridge_mod.BridgeConfig()
    b_cfg.admin_token = "bridge-admin-tok"
    b_cfg.token = "bridge-mcp-tok"
    b_cfg.data_tasks_data_root = data_root
    b_cfg.research_home = tmp_path / "research-home"
    b_cfg.host_runner_url = ""
    bridge = bridge_mod.ResearchDataBridge(b_cfg)

    init_res = await bridge.initialize_host_runner_on_startup()
    assert init_res["owner_lock_held"] is True

    ae_entered = asyncio.Event()
    ae_release = asyncio.Event()
    observed_lock_held_at_ae_entry: list[bool] = []
    observed_handed_off_at_ae_entry: list[bool] = []

    ae_lock_mod = bridge_mod._load_alphaengine_lock_module()

    async def _slow_ae_drain(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        observed_lock_held_at_ae_entry.append(bridge.has_host_runner_owner_lock())
        observed_handed_off_at_ae_entry.append(bridge._host_runner_ownership_handed_off)
        ae_entered.set()
        await ae_release.wait()

    monkeypatch.setattr(
        ae_lock_mod,
        "drain_and_release_alphaengine_owner_lock",
        create_autospec(
            ae_lock_mod.drain_and_release_alphaengine_owner_lock,
            side_effect=_slow_ae_drain,
        ),
    )

    close_task = asyncio.create_task(bridge.close())
    await asyncio.wait_for(ae_entered.wait(), timeout=5.0)
    try:
        # Even while AlphaEngine close is still blocked, host-runner lock is ALREADY released
        assert observed_lock_held_at_ae_entry == [False]
        assert observed_handed_off_at_ae_entry == [True]
        assert bridge.has_host_runner_owner_lock() is False

        probe_lock = shared_host_runner.HostRunnerOwnerLock(
            data_root,
            service_name="com.dalton.host-task-daemon",
        )
        probe_lock.acquire(timeout_s=0.0)
        probe_lock.release()
    finally:
        ae_release.set()
        await asyncio.wait_for(close_task, timeout=5.0)


@pytest.mark.asyncio
async def test_bridge_host_run_aborts_before_go_when_ownership_handed_off_before_registration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When ownership is handed off while the gate child waits before registration write,
    `_write_host_runner_state_file_sync` skips writing, the child NEVER receives `GO`,
    its process group is stopped, and `host-run` returns an error.
    """
    monkeypatch.delenv("DALTON_HOST_RUNNER_URL", raising=False)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")

    data_root = tmp_path / "pre-go-handoff-data"
    data_root.mkdir(parents=True, exist_ok=True)
    executed_flag = tmp_path / "child-must-never-run.flag"
    _make_bbg_script(
        data_root,
        f'touch "{executed_flag}"\necho \'{{"ok": true}}\'',
    )

    b_cfg = bridge_mod.BridgeConfig()
    b_cfg.admin_token = "bridge-admin-tok"
    b_cfg.token = "bridge-mcp-tok"
    b_cfg.data_tasks_data_root = data_root
    b_cfg.research_home = tmp_path / "research-home"
    b_cfg.repo_python = Path(sys.executable)
    b_cfg.host_task_sigterm_grace_s = 0.1
    b_cfg.host_runner_url = ""
    bridge = bridge_mod.ResearchDataBridge(b_cfg)

    init_res = await bridge.initialize_host_runner_on_startup()
    assert init_res["owner_lock_held"] is True

    tracked: dict[int, tuple[str, str]] = {}
    orig_create = asyncio.create_subprocess_exec

    async def _wrapped_create(*args: Any, **kwargs: Any) -> Any:
        proc = await orig_create(*args, **kwargs)
        tracked[int(proc.pid)] = ("Tue Dec  1 02:00:00 2026", " ".join(str(a) for a in args))
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _wrapped_create)
    handoff_triggered = [False]

    def _ps_and_handoff_before_registration() -> list[tuple[int, int, str, str]]:
        rows: list[tuple[int, int, str, str]] = []
        for pgid, (lstart, cmd) in list(tracked.items()):
            shared_host_runner._reap_pgid_zombies(pgid)
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                tracked.pop(pgid, None)
                continue
            except PermissionError:
                pass
            rows.append((pgid, pgid, lstart, cmd))
        # Trigger handoff on the leader-lstart check right before state registration write
        if rows and not handoff_triggered[0]:
            handoff_triggered[0] = True
            bridge.release_host_runner_owner_lock()
        return rows

    bridge._host_ps_list_fn = create_autospec(
        shared_host_runner._list_host_processes_ps,
        side_effect=_ps_and_handoff_before_registration,
    )

    state_file = data_root / shared_host_runner.HOST_TASK_STATE_FILENAME
    assert not state_file.exists()

    with caplog.at_level("WARNING"):
        code, payload = await bridge.handle_data_task_host_run(
            {
                "generation": 5,
                "run_id": "pre-go-handoff-run",
                "job_key": "bbg-data-pull-asia",
                "host_mode": "run",
                "timeout": 15,
                "no_output_timeout": 15,
            }
        )

    assert handoff_triggered[0] is True
    assert code == 503
    assert payload == {"ok": False, "error": "owner_lock_not_held"}
    assert not executed_flag.exists(), "Child script must NEVER receive GO or execute after handoff"
    assert not state_file.exists(), "State file must not be written after handoff"
    assert bridge._host_active_runs == {}
    assert bridge._host_running_procs == {}
    # Every spawned gate process group must be gone
    for pgid in list(tracked.keys()):
        shared_host_runner._reap_pgid_zombies(pgid)
        with pytest.raises(ProcessLookupError):
            os.killpg(pgid, 0)
    assert any(
        "Skipping host runner state file write" in rec.getMessage()
        for rec in caplog.records
    )


def test_bridge_corrupt_state_archive_and_writes_blocked_without_lock_or_after_handoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """State file writes and corrupt-state `os.replace` archiving are skipped with warning
    both when the lock was never acquired and after ownership handoff.
    """
    monkeypatch.delenv("DALTON_HOST_RUNNER_URL", raising=False)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")

    data_root = tmp_path / "archive-guard-data"
    data_root.mkdir(parents=True, exist_ok=True)
    state_file = data_root / shared_host_runner.HOST_TASK_STATE_FILENAME
    corrupt_raw = "{corrupt-must-not-be-archived-without-lock"
    state_file.write_text(corrupt_raw, encoding="utf-8")

    b_cfg = bridge_mod.BridgeConfig()
    b_cfg.data_tasks_data_root = data_root
    b_cfg.research_home = tmp_path / "research-home"
    b_cfg.host_runner_url = ""
    bridge = bridge_mod.ResearchDataBridge(b_cfg)
    bridge._host_ps_list_fn = create_autospec(
        shared_host_runner._list_host_processes_ps,
        return_value=[],
    )

    # 1. Never acquired lock: write & corrupt archive are both skipped
    with caplog.at_level("WARNING"):
        assert bridge._write_host_runner_state_file_sync(max_seen_generation=7) is False
        bridge._enter_fence_lost_on_corrupt_state_sync()
    assert state_file.is_file()
    assert state_file.read_text(encoding="utf-8") == corrupt_raw
    assert list(data_root.glob(".dalton-host-runner-state.json.corrupt-*")) == []
    assert not (data_root / shared_host_runner.HOST_TASK_FENCE_LOST_FILENAME).exists()
    assert any("Skipping corrupt host runner state file archive" in rec.getMessage() for rec in caplog.records)

    # 2. Acquire lock then hand off -> corrupt archive is still skipped
    caplog.clear()
    assert bridge.acquire_host_runner_owner_lock()[0]
    bridge.release_host_runner_owner_lock()
    with caplog.at_level("WARNING"):
        assert bridge._archive_corrupt_host_runner_state_file_sync() is False
        bridge._enter_fence_lost_on_corrupt_state_sync()
    assert state_file.is_file()
    assert state_file.read_text(encoding="utf-8") == corrupt_raw
    assert list(data_root.glob(".dalton-host-runner-state.json.corrupt-*")) == []
    assert any("Skipping corrupt host runner state file archive" in rec.getMessage() for rec in caplog.records)


def test_bridge_repo_env_host_runner_url_propagates_config_env_import_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When `src.dalton.config_env` cannot be imported, no secondary literal parser fallback runs."""
    monkeypatch.setattr(
        bridge_mod,
        "_import_dalton_config_env",
        create_autospec(
            bridge_mod._import_dalton_config_env,
            side_effect=ModuleNotFoundError("No module named 'src.dalton.config_env'"),
        ),
    )
    with pytest.raises(ModuleNotFoundError):
        bridge_mod._read_repo_env_host_runner_url({})


@pytest.mark.asyncio
async def test_daemon_admin_undrain_auth_clears_draining_and_resumes_intake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /admin/undrain requires admin token, clears draining state (even after 409 drain timeout
    or while an in-flight drain is waiting), and restores host-run intake without restarting."""
    data_root = tmp_path / "undrain-data"
    data_root.mkdir(parents=True, exist_ok=True)
    started_flag = tmp_path / "undrain-started.flag"
    release_flag = tmp_path / "undrain-release.flag"
    _make_bbg_script(
        data_root,
        f'touch "{started_flag}"\n'
        f'while [ ! -f "{release_flag}" ]; do sleep 0.05; done\n'
        'echo \'{"ok": true, "finished": true}\'',
    )

    cfg = daemon_mod.HostTaskDaemonConfig(
        host="127.0.0.1",
        port=0,
        data_tasks_data_root=data_root,
        research_home=tmp_path / "research-home",
        repo_python=Path(sys.executable),
        admin_token="undrain-admin-secret",
        mcp_token="undrain-mcp-nonadmin",
        host_task_sigterm_grace_s=0.2,
    )
    rt = daemon_mod.HostTaskDaemonRuntime(cfg)
    await rt.start()
    try:
        assert rt.manager is not None
        _attach_live_ps_autospec(rt.manager, monkeypatch)
        admin_hdrs = {"Authorization": "Bearer undrain-admin-secret"}

        # Auth & method guards on /admin/undrain
        c401, _ = await _drive_daemon_http(rt, "POST", "/admin/undrain")
        assert c401 == 401
        c403, _ = await _drive_daemon_http(
            rt,
            "POST",
            "/admin/undrain",
            headers={"Authorization": "Bearer undrain-mcp-nonadmin"},
        )
        assert c403 == 403
        c405, _ = await _drive_daemon_http(rt, "GET", "/admin/undrain", headers=admin_hdrs)
        assert c405 == 405

        # Start an active host task so drain times out with 409
        run_task = asyncio.create_task(
            _drive_daemon_http(
                rt,
                "POST",
                "/internal/data-tasks/host-run",
                headers=admin_hdrs,
                body={
                    "generation": 20,
                    "run_id": "undrain-run-1",
                    "job_key": "bbg-data-pull-asia",
                    "host_mode": "run",
                    "timeout": 20,
                    "no_output_timeout": 20,
                },
            )
        )
        deadline = asyncio.get_running_loop().time() + 10.0
        while not started_flag.exists():
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.05)

        to_code, to_body = await _drive_daemon_http(
            rt,
            "POST",
            "/admin/drain",
            headers=admin_hdrs,
            body={"timeout": 0.1},
        )
        assert to_code == 409
        assert to_body["draining"] is True

        # While draining, new host-run is rejected with 503 service_draining
        rej_code, rej_body = await _drive_daemon_http(
            rt,
            "POST",
            "/internal/data-tasks/host-run",
            headers=admin_hdrs,
            body={
                "generation": 21,
                "run_id": "undrain-run-blocked",
                "job_key": "bbg-data-pull-asia",
                "host_mode": "run",
                "timeout": 10,
                "no_output_timeout": 10,
            },
        )
        assert rej_code == 503
        assert rej_body.get("error") == "service_draining"

        # Start a longer in-flight drain and immediately cancel it with POST /admin/undrain
        slow_drain_task = asyncio.create_task(
            _drive_daemon_http(
                rt,
                "POST",
                "/admin/drain",
                headers=admin_hdrs,
                body={"timeout": 5.0},
            )
        )
        await asyncio.sleep(0.1)

        ud_code, ud_body = await _drive_daemon_http(
            rt,
            "POST",
            "/admin/undrain",
            headers=admin_hdrs,
        )
        assert ud_code == 200
        assert ud_body["ok"] is True
        assert ud_body["status"] == "active"
        assert ud_body["draining"] is False
        assert ud_body["owner_lock_held"] is True

        slow_code, slow_body = await asyncio.wait_for(slow_drain_task, timeout=5.0)
        assert slow_code == 409
        assert slow_body["error"] == "drain_cancelled"

        # /healthz confirms daemon is healthy and accepting again
        hz_code, hz_body = await _drive_daemon_http(rt, "GET", "/healthz")
        assert hz_code == 200
        assert hz_body["ok"] is True
        assert hz_body["draining"] is False
        assert hz_body["owner_lock_held"] is True

        # Release the first task and verify a brand-new host-run succeeds after undrain
        release_flag.write_text("go\n", encoding="utf-8")
        r1_code, r1_body = await asyncio.wait_for(run_task, timeout=10.0)
        assert r1_code == 200
        assert r1_body["ok"] is True

        r2_code, r2_body = await _drive_daemon_http(
            rt,
            "POST",
            "/internal/data-tasks/host-run",
            headers=admin_hdrs,
            body={
                "generation": 22,
                "run_id": "undrain-run-2",
                "job_key": "bbg-data-pull-asia",
                "host_mode": "run",
                "timeout": 10,
                "no_output_timeout": 10,
            },
        )
        assert r2_code == 200
        assert r2_body["ok"] is True
    finally:
        release_flag.write_text("go\n", encoding="utf-8")
        await rt.close()
