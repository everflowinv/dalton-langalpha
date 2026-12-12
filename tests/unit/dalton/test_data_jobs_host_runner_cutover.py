"""Acceptance tests for Batch 5 Step 3: host data-task cutover to `host_task_daemon.py` (:8952).

Covers the 4 acceptance criteria in `.agy/design_278.md` §5 Step 3:
1. When `:8952` holds `.dalton-host-runner.owner.lock`, starting the legacy bridge does not
   read `.dalton-host-runner-state.json` or kill `:8952`'s in-flight process group;
   `/feishu/*` keeps serving `200` while `/internal/data-tasks/*` returns `503`.
2. When the legacy bridge holds the owner lock, starting `:8952` immediately exits with
   `HostRunnerLockBusyError`; when `DALTON_HOST_RUNNER_URL` targets `:8952`, the bridge
   yields without taking the lock and returns `503 host_tasks_migrated_to_daemon`.
3. Under Everflow with `DALTON_HOST_RUNNER_URL` set, `host_runner.py` targets `:8952`
   (even with `RESEARCHDATA_BRIDGE` disabled) using `DALTON_HOST_TASK_ADMIN_TOKEN` with
   symmetric fallback to `DALTON_BRIDGE_ADMIN_TOKEN` and matching headers; under `CORE`,
   `get_dalton_host_runner_base_url()` has no default and fails closed (`host_runner_unconfigured`).
4. `DALTON_HOST_TASK_ADMIN_TOKEN` is registered as server-only and stripped from sandbox
   environments and redacted from logs.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest

import scripts.dalton.ops.prod.host_task_daemon as daemon_mod
import scripts.dalton.researchdata_bridge as bridge_mod
from scripts.dalton.research_runtime import host_runner as shared_host_runner
from src.dalton import settings as dalton_settings
from src.dalton.data_jobs import host_runner as hr_mod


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
    tracked: dict[int, tuple[str, str]] = {}
    orig_create = asyncio.create_subprocess_exec

    async def _wrapped_create(*args: Any, **kwargs: Any) -> Any:
        proc = await orig_create(*args, **kwargs)
        pgid = int(proc.pid)
        tracked[pgid] = ("Tue Dec  1 02:00:00 2026", " ".join(str(a) for a in args))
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


async def _drive_http(
    handler_fn: Any,
    target_obj: Any,
    method: str,
    path: str,
    *,
    host_header: str,
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
    req_headers = {
        "Host": host_header,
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
    await handler_fn(target_obj, reader, writer)
    written = b"".join(call.args[0] for call in writer.write.call_args_list)
    status_line = written.split(b"\r\n", 1)[0].decode("utf-8")
    status_code = int(status_line.split(" ")[1])
    resp_body = written.split(b"\r\n\r\n", 1)[1]
    return status_code, json.loads(resp_body.decode("utf-8"))


# ---------------------------------------------------------------------------
# Acceptance 1: Daemon holds lock -> bridge skips state read/recovery,
# does not kill daemon's in-flight pgid, /feishu/* stays 200, data-tasks -> 503
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_acceptance1_daemon_holds_lock_bridge_does_not_kill_inflight_pgid_and_keeps_feishu(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DALTON_HOST_RUNNER_URL", raising=False)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")

    data_root = tmp_path / "openclaw-data"
    data_root.mkdir(parents=True, exist_ok=True)
    started_flag = tmp_path / "daemon-task-started.flag"
    release_flag = tmp_path / "daemon-task-release.flag"
    _make_bbg_script(
        data_root,
        f'touch "{started_flag}"\n'
        f'while [ ! -f "{release_flag}" ]; do sleep 0.05; done\n'
        'echo \'{"ok": true, "owner": "daemon"}\'',
    )

    d_cfg = daemon_mod.HostTaskDaemonConfig(
        host="127.0.0.1",
        port=0,
        data_tasks_data_root=data_root,
        research_home=tmp_path / "research-home",
        repo_python=Path(sys.executable),
        admin_token="daemon-admin-secret",
        host_task_sigterm_grace_s=0.2,
    )
    daemon_rt = daemon_mod.HostTaskDaemonRuntime(d_cfg)
    await daemon_rt.start()
    try:
        assert daemon_rt.manager is not None
        _attach_live_ps_autospec(daemon_rt.manager, monkeypatch)

        # Start an in-flight host task on :8952
        daemon_run_task = asyncio.create_task(
            daemon_rt.manager.handle_data_task_host_run(
                {
                    "generation": 1,
                    "run_id": "daemon-inflight-1",
                    "job_key": "bbg-data-pull-asia",
                    "host_mode": "run",
                    "timeout": 20,
                    "no_output_timeout": 20,
                }
            )
        )
        deadline = asyncio.get_running_loop().time() + 10.0
        while not started_flag.exists():
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.05)

        state_file = data_root / shared_host_runner.HOST_TASK_STATE_FILENAME
        active_snapshot = json.loads(state_file.read_text(encoding="utf-8"))
        assert len(active_snapshot["pgids"]) == 1
        live_pgid = active_snapshot["pgids"][0]

        # Now start legacy bridge on the SAME data_root without config yield:
        b_cfg = bridge_mod.BridgeConfig()
        b_cfg.admin_token = "bridge-admin-secret"
        b_cfg.token = "bridge-mcp-secret"
        b_cfg.data_tasks_data_root = data_root
        b_cfg.research_home = tmp_path / "research-home"
        b_cfg.host_runner_url = ""
        bridge = bridge_mod.ResearchDataBridge(b_cfg)

        read_state_spy = create_autospec(bridge._read_host_runner_state_file_sync)
        monkeypatch.setattr(bridge, "_read_host_runner_state_file_sync", read_state_spy)
        feishu_spy = create_autospec(
            bridge.handle_feishu_bot_info,
            return_value=(200, {"ok": True, "bot_name": "Everflow"}),
        )
        monkeypatch.setattr(bridge, "handle_feishu_bot_info", feishu_spy)

        init_res = await bridge.initialize_host_runner_on_startup()
        assert init_res["skipped"] is True
        assert init_res["reason"] == "owner_lock_not_held"
        assert init_res["owner_lock_held"] is False
        assert read_state_spy.call_count == 0

        # Daemon's in-flight process group must still be alive
        os.killpg(live_pgid, 0)

        # Bridge /internal/data-tasks/* returns 503 while /feishu/* continues returning 200
        bridge_hdrs = {"Authorization": "Bearer bridge-admin-secret"}
        for route in ("/internal/data-tasks/host-run", "/internal/data-tasks/host-kill"):
            code, payload = await _drive_http(
                bridge_mod._handle_client,
                bridge,
                "POST",
                route,
                host_header="127.0.0.1:8960",
                headers=bridge_hdrs,
                body={"generation": 2},
            )
            assert code == 503
            assert payload == {"ok": False, "error": "owner_lock_not_held"}

        feishu_code, feishu_payload = await _drive_http(
            bridge_mod._handle_client,
            bridge,
            "POST",
            "/feishu/bot-info",
            host_header="127.0.0.1:8960",
            headers=bridge_hdrs,
            body={},
        )
        assert feishu_code == 200
        assert feishu_payload == {"ok": True, "bot_name": "Everflow"}

        # Release daemon's in-flight task and verify it completed undisturbed
        release_flag.write_text("done\n", encoding="utf-8")
        d_code, d_body = await asyncio.wait_for(daemon_run_task, timeout=10.0)
        assert d_code == 200
        assert d_body["ok"] is True
        assert d_body["exit_code"] == 0
    finally:
        release_flag.write_text("cleanup\n", encoding="utf-8")
        await daemon_rt.close()


# ---------------------------------------------------------------------------
# Acceptance 2: Bridge holds lock -> daemon exits immediately with HostRunnerLockBusyError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_acceptance2_bridge_holds_lock_daemon_fails_fast_with_lock_busy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DALTON_HOST_RUNNER_URL", raising=False)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")

    data_root = tmp_path / "openclaw-data"
    data_root.mkdir(parents=True, exist_ok=True)

    b_cfg = bridge_mod.BridgeConfig()
    b_cfg.admin_token = "bridge-admin-secret"
    b_cfg.token = "bridge-mcp-secret"
    b_cfg.data_tasks_data_root = data_root
    b_cfg.research_home = tmp_path / "research-home"
    b_cfg.host_runner_url = ""
    bridge = bridge_mod.ResearchDataBridge(b_cfg)

    try:
        init_res = await bridge.initialize_host_runner_on_startup()
        assert init_res["owner_lock_held"] is True

        manager_factory = create_autospec(daemon_mod.HostTaskManager)
        d_cfg = daemon_mod.HostTaskDaemonConfig(
            host="127.0.0.1",
            port=0,
            data_tasks_data_root=data_root,
            research_home=tmp_path / "research-home",
            repo_python=Path(sys.executable),
            admin_token="daemon-admin-secret",
            lock_timeout_s=0.0,
        )
        daemon_rt = daemon_mod.HostTaskDaemonRuntime(d_cfg, manager_factory=manager_factory)
        with pytest.raises(daemon_mod.HostRunnerLockBusyError) as exc_info:
            await daemon_rt.start()
        assert "com.dalton.researchdata-bridge" in str(exc_info.value)
        assert manager_factory.call_count == 0
    finally:
        await bridge.close()


# ---------------------------------------------------------------------------
# Acceptance 3: Backend settings + host_runner.py routing (Everflow vs Core)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_acceptance3_everflow_routes_to_daemon_without_bridge_cap_and_core_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 3a. Everflow + DALTON_HOST_RUNNER_URL=:8952 + RESEARCHDATA_BRIDGE disabled -> hits :8952
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_CAP_DATA_JOBS", "true")
    monkeypatch.setenv("DALTON_CAP_RESEARCHDATA_BRIDGE", "false")
    monkeypatch.setenv("DALTON_HOST_RUNNER_URL", "http://host.docker.internal:8952")
    monkeypatch.setenv("DALTON_HOST_TASK_ADMIN_TOKEN", "daemon-only-admin-secret")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "legacy-bridge-admin-secret")

    assert dalton_settings.get_dalton_host_runner_base_url() == "http://host.docker.internal:8952"
    assert dalton_settings.get_dalton_host_task_admin_token() == "daemon-only-admin-secret"

    captured_calls: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    mock_client = create_autospec(httpx.AsyncClient, instance=True)
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = False

    async def _fake_post(url: str, *, json: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
        captured_calls.append((url, dict(headers), dict(json)))
        if url.endswith("/host-kill"):
            payload = {"ok": True, "confirmed": True, "max_seen_generation": json["generation"]}
        else:
            payload = {"ok": True, "exit_code": 0, "exit_confirmed": True, "stdout": "ok"}
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    mock_client.post.side_effect = _fake_post
    client_factory = create_autospec(httpx.AsyncClient, return_value=mock_client)
    monkeypatch.setattr(hr_mod.httpx, "AsyncClient", client_factory)

    run_out = await hr_mod.post_bridge_host_run(
        generation=3,
        run_id="cutover-run-1",
        job_key="bbg-data-pull-asia",
        host_mode="run",
        scheduled_slot_utc="2026-12-07T10:00:00Z",
        timeout=60,
    )
    assert run_out.ok is True
    assert run_out.exit_confirmed is True

    kill_out = await hr_mod.post_bridge_host_kill(generation=4, run_id="cutover-run-1")
    assert kill_out.ok is True
    assert kill_out.confirmed is True

    assert [u for u, _, _ in captured_calls] == [
        "http://host.docker.internal:8952/internal/data-tasks/host-run",
        "http://host.docker.internal:8952/internal/data-tasks/host-kill",
    ]
    for _url, hdrs, _body in captured_calls:
        assert hdrs["Authorization"] == "Bearer daemon-only-admin-secret"
        assert hdrs["X-Dalton-Host-Task-Token"] == "daemon-only-admin-secret"

    # Verify daemon accepts those exact headers (auth symmetry with host_task_daemon.py)
    daemon_rt = daemon_mod.HostTaskDaemonRuntime(
        daemon_mod.HostTaskDaemonConfig(
            host="127.0.0.1",
            port=0,
            data_tasks_data_root=tmp_path / "daemon-auth-data",
            research_home=tmp_path / "research-home",
            repo_python=Path(sys.executable),
            admin_token="daemon-only-admin-secret",
        )
    )
    await daemon_rt.start()
    try:
        sent_hdrs = {k: v for k, v in captured_calls[1][1].items() if k.lower() != "content-type"}
        status_code, resp_json = await _drive_http(
            daemon_mod._handle_client,
            daemon_rt,
            "POST",
            "/internal/data-tasks/host-kill",
            host_header="127.0.0.1:8952",
            headers=sent_hdrs,
            body={"generation": 4},
        )
        assert status_code == 200
        assert resp_json["confirmed"] is True
    finally:
        await daemon_rt.close()

    # 3b. Token fallback: DALTON_HOST_TASK_ADMIN_TOKEN unset -> falls back to DALTON_BRIDGE_ADMIN_TOKEN
    captured_calls.clear()
    monkeypatch.delenv("DALTON_HOST_TASK_ADMIN_TOKEN", raising=False)
    kill_fb = await hr_mod.post_bridge_host_kill(generation=5)
    assert kill_fb.confirmed is True
    assert captured_calls[0][1]["Authorization"] == "Bearer legacy-bridge-admin-secret"
    assert captured_calls[0][1]["X-Dalton-Host-Task-Token"] == "legacy-bridge-admin-secret"

    # 3c. Loopback rewrite inside Docker under Everflow
    monkeypatch.setenv("DALTON_HOST_RUNNER_URL", "http://127.0.0.1:8952")
    real_exists = os.path.exists
    monkeypatch.setattr(
        os.path,
        "exists",
        create_autospec(
            os.path.exists,
            side_effect=lambda p: True if str(p) == "/.dockerenv" else real_exists(p),
        ),
    )
    rewritten = dalton_settings.get_dalton_host_runner_base_url()
    assert rewritten.endswith(":8952")
    assert "127.0.0.1" not in rewritten

    # 3d. Everflow without DALTON_HOST_RUNNER_URL fails closed (never falls back to legacy :8960)
    monkeypatch.delenv("DALTON_HOST_RUNNER_URL", raising=False)
    monkeypatch.setenv("DALTON_CAP_RESEARCHDATA_BRIDGE", "true")
    monkeypatch.delenv("DALTON_BRIDGE_URL", raising=False)
    monkeypatch.delenv("DALTON_RESEARCHDATA_URL", raising=False)
    monkeypatch.delenv("DALTON_BRIDGE_PORT", raising=False)
    captured_calls.clear()
    unconfigured_out = await hr_mod.post_bridge_host_run(
        generation=5,
        run_id="unconfigured-ef",
        job_key="bbg-data-pull-asia",
        host_mode="run",
        scheduled_slot_utc="2026-12-07T10:00:00Z",
        timeout=60,
    )
    assert unconfigured_out.ok is False
    assert unconfigured_out.failure_reason == "host_bridge_error:host_runner_unconfigured"
    assert captured_calls == []

    # 3e. DATA_JOBS capability disabled -> fail closed with capability_disabled
    monkeypatch.setenv("DALTON_CAP_DATA_JOBS", "false")
    monkeypatch.setenv("DALTON_HOST_RUNNER_URL", "http://host.docker.internal:8952")
    assert dalton_settings.get_dalton_host_runner_base_url() == ""
    captured_calls.clear()
    disabled_out = await hr_mod.post_bridge_host_run(
        generation=6,
        run_id="disabled-run",
        job_key="bbg-data-pull-asia",
        host_mode="run",
        scheduled_slot_utc="2026-12-07T10:00:00Z",
        timeout=60,
    )
    assert disabled_out.ok is False
    assert disabled_out.failure_reason == "host_bridge_error:capability_disabled"
    assert captured_calls == []

    # 3f. CORE profile: default returns "" (DATA_JOBS off), and even with DATA_JOBS=true
    # has NO default URL (never falls back to :8960 or host.docker.internal) -> host_runner_unconfigured
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.delenv("DALTON_HOST_RUNNER_URL", raising=False)
    monkeypatch.delenv("DALTON_CAP_DATA_JOBS", raising=False)
    assert dalton_settings.get_dalton_host_runner_base_url() == ""

    monkeypatch.setenv("DALTON_CAP_DATA_JOBS", "true")
    monkeypatch.setenv("DALTON_CAP_RESEARCHDATA_BRIDGE", "true")
    assert dalton_settings.get_dalton_host_runner_base_url() == ""
    captured_calls.clear()
    core_out = await hr_mod.post_bridge_host_run(
        generation=7,
        run_id="core-unconfigured",
        job_key="bbg-data-pull-asia",
        host_mode="run",
        scheduled_slot_utc="2026-12-07T10:00:00Z",
        timeout=60,
    )
    assert core_out.ok is False
    assert core_out.failure_reason == "host_bridge_error:host_runner_unconfigured"
    assert captured_calls == []


# ---------------------------------------------------------------------------
# Acceptance 4: DALTON_HOST_TASK_ADMIN_TOKEN sandbox stripping & log redaction
# ---------------------------------------------------------------------------


def test_acceptance4_host_task_admin_token_server_only_sandbox_strip_and_log_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_tok = "htd-super-secret-admin-token-281"
    monkeypatch.setenv("DALTON_HOST_TASK_ADMIN_TOKEN", secret_tok)

    # 1. Server-only credential registry membership
    assert "DALTON_HOST_TASK_ADMIN_TOKEN" in dalton_settings._BASE_SERVER_ONLY_CREDENTIAL_ENV_NAMES
    assert "DALTON_HOST_TASK_ADMIN_TOKEN" in dalton_settings.SERVER_ONLY_CREDENTIAL_ENV_NAMES
    assert dalton_settings.is_server_only_credential_env_name("DALTON_HOST_TASK_ADMIN_TOKEN") is True

    # 2. Managed secret token values and log redaction
    assert secret_tok in dalton_settings.managed_secret_token_values()
    redacted = dalton_settings.redact_managed_tokens(
        f"host task auth failed header=Bearer {secret_tok}"
    )
    assert secret_tok not in redacted
    assert "***" in redacted

    # 3. Sandbox env stripping removes both the variable by name and any variable leaking its value
    sandbox_env = {
        "DALTON_HOST_TASK_ADMIN_TOKEN": secret_tok,
        "LEAKED_COPY": f"prefix-{secret_tok}-suffix",
        "SAFE_VAR": "public-value",
    }
    cleaned = dalton_settings.sanitize_sandbox_env_vars(sandbox_env)
    assert "DALTON_HOST_TASK_ADMIN_TOKEN" not in cleaned
    assert "LEAKED_COPY" not in cleaned
    assert cleaned["SAFE_VAR"] == "public-value"
