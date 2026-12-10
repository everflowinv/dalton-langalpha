"""Tests for Batch 4 Step 3: --batch4 preflight, b4_pre snapshots, single-level B4->b3b_steady
rollback, live-lock-holder handoff branches, check_bridge.sh staged assertions, realrun scripts,
and static CLI/path verification of BATCH4_CONNECTORS_SWITCH_RUNBOOK.md.

All tests are strictly offline: fake `launchctl`, `docker`, `curl`, and `create_autospec`
doubles replace every external service or process call.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import signal
import subprocess
import sys
import textwrap
import time
from typing import Any
from unittest.mock import create_autospec

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]

# Fake `launchctl`: only the legacy researchdata-bridge is loaded (check_bridge.sh runs its :8960 checks).
_FAKE_LAUNCHCTL_BRIDGE_LOADED = "#!/bin/sh\ncase \"$*\" in *com.dalton.researchdata-bridge*) exit 0;; esac\nexit 113\n"
PROD_OPS = REPO_ROOT / "scripts" / "dalton" / "ops" / "prod"
PREFLIGHT_PY = PROD_OPS / "preflight.py"
SNAPSHOT_SH = PROD_OPS / "snapshot_research_host.sh"
ROLLBACK_B4_SH = PROD_OPS / "rollback_batch4_connectors.sh"
ROLLBACK_LEGACY_SH = PROD_OPS / "rollback_research_host.sh"
HANDOFF_LIB_SH = PROD_OPS / "_research_host_handoff_lib.sh"
DEPLOY_MAIN_SH = PROD_OPS / "deploy_main.sh"
RUNBOOK_B4_MD = PROD_OPS / "BATCH4_CONNECTORS_SWITCH_RUNBOOK.md"
MIGRATE_B4_PY = PROD_OPS / "migrate_automation_instructions_b4.py"
CHECK_BRIDGE_SH = REPO_ROOT / "scripts" / "dalton" / "check_bridge.sh"
CHECK_CORE_PY = REPO_ROOT / "scripts" / "dalton" / "ops" / "check_core_release_package.py"

_TRACKED_STATE_FILES: list[Path] = []


def _kill_pid_quiet(pid: Any) -> None:
    if not isinstance(pid, int) or pid <= 1:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.05)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


@pytest.fixture(autouse=True)
def _cleanup_harness_lock_holders() -> Any:
    yield
    while _TRACKED_STATE_FILES:
        sf = _TRACKED_STATE_FILES.pop()
        if not sf.is_file():
            continue
        try:
            st = json.loads(sf.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(st, dict):
            _kill_pid_quiet(st.get("lock_holder_pid"))
            for p in st.get("extra_lock_pids") or []:
                _kill_pid_quiet(p)


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


preflight = _load_module("dalton_preflight_b4_manual_under_test", PREFLIGHT_PY)


def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _make_plist(path: Path, label: str, env_vars: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "Label": label,
        "ProgramArguments": ["/usr/bin/true"],
        "EnvironmentVariables": env_vars,
    }
    path.write_bytes(plistlib.dumps(payload))
    path.chmod(0o644)
    return path


def _make_passing_short_obs(
    *,
    unobserved_seconds: float = 600.0,
    effective_seconds: float = 345000.0,
    t_metrics_live: str = "2026-11-24T00:00:00+00:00",
    last_sample_at: str = "2026-11-29T00:00:00+00:00",
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "t_metrics_live": t_metrics_live,
        "last_sample_at": last_sample_at,
        "last_sample_valid": True,
        "effective_observation_seconds": effective_seconds,
        "unobserved_seconds": unobserved_seconds,
        "unobserved_windows": (
            [
                {
                    "start": "2026-11-25T01:00:00+00:00",
                    "end": "2026-11-25T01:10:00+00:00",
                    "duration_seconds": unobserved_seconds,
                    "reason": "gap_exceeded",
                }
            ]
            if unobserved_seconds > 0
            else []
        ),
        "services": {
            "research_host_8951": {
                "last_boot_id": "boot-rh-1",
                "http_200_samples": 4500,
                "non_200_samples": 0,
                "draining_true_samples": 0,
                "last_http_status": 200,
                "last_draining": False,
                "accumulated": {
                    "connector_metrics": {
                        "company-wiki": {"requests": 8, "ok": 8, "errors": 0, "timeouts": 0, "server_5xx": 0},
                        "guidepoint": {"requests": 6, "ok": 6, "errors": 0, "timeouts": 0, "server_5xx": 0},
                        "sales-notes": {"requests": 4, "ok": 4, "errors": 0, "timeouts": 0, "server_5xx": 0},
                        "tmtb": {"requests": 3, "ok": 3, "errors": 0, "timeouts": 0, "server_5xx": 0},
                        "funda-ai": {"requests": 2, "ok": 2, "errors": 0, "timeouts": 0, "server_5xx": 0},
                        "federated": {"requests": 5, "ok": 5, "errors": 0, "timeouts": 0, "server_5xx": 0},
                    },
                    "ingest_metrics": {
                        "wiki": {"requests": 2, "ok": 2, "errors": 0, "timeouts": 0, "server_5xx": 0},
                    },
                },
            },
            "legacy_bridge_8960": {
                "last_boot_id": "boot-lb-1",
                "http_200_samples": 4500,
                "non_200_samples": 0,
                "draining_true_samples": 0,
                "last_http_status": 200,
                "last_draining": False,
                "accumulated": {
                    "route_metrics": {
                        "alphaengine": {"real": 10, "real_ok": 10, "failures": 0, "timeouts": 0, "server_5xx": 0},
                    },
                    "legacy_forwarded_calls_by_route": {
                        "company-wiki": {"real": 1, "real_ok": 1, "failures": 0, "timeouts": 0, "server_5xx": 0},
                    },
                    "legacy_forwarded_ingests_by_target": {
                        "wiki": {"real": 1, "real_ok": 1, "failures": 0, "timeouts": 0, "server_5xx": 0},
                    },
                },
            },
        },
        "public_stdio_observable": True,
        "public_stdio_sources": {
            "dalton_sec": {"baseline_established": True, "accumulated": {"requests": 4, "ok": 4, "failures": 0, "timeouts": 0}},
            "dalton_macro": {"baseline_established": True, "accumulated": {"requests": 3, "ok": 3, "failures": 0, "timeouts": 0}},
        },
        "guidepoint": {
            "owner_lock_held": True,
            "standby": False,
            "owner_lock_violation_samples": 0,
            "refresh_success_delta": 12,
            "post_refresh_search_ok_delta": 12,
            "refresh_error_count": 0,
            "tmp_files_count": 0,
        },
    }


def _build_b4_harness(tmp_path: Path) -> dict[str, Any]:
    """Create a fully isolated Batch 4 cutover/rollback test environment with stateful fakes."""
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    state_file = tmp_path / "fake_state.json"
    calls_log = tmp_path / "calls.log"
    migrate_log = tmp_path / "migrate.log"

    cutover_dir = repo / "var" / "dalton" / "cutover-snapshots" / "research-host"
    cutover_dir.mkdir(parents=True)
    (repo / "docker-compose.yml").write_text("services:\n  backend:\n    image: test\n  edge:\n    image: test\n", encoding="utf-8")
    (repo / "docker-compose.dalton.yml").write_text("services:\n  backend:\n    image: test\n  edge:\n    image: test\n", encoding="utf-8")
    os.symlink(REPO_ROOT / "src", repo / "src")
    os.symlink(REPO_ROOT / "scripts", repo / "scripts")

    # Frontend releases: rel-b3b (before) & rel-b4 (after)
    for rel_name, build_id in (("rel-b3b", "b3b-100"), ("rel-b4", "b4-200")):
        rdir = repo / "web" / "releases" / rel_name
        (rdir / "assets").mkdir(parents=True)
        (rdir / "help").mkdir(parents=True)
        (rdir / "index.html").write_text("<html></html>\n", encoding="utf-8")
        (rdir / "help" / "index.html").write_text("<html>help</html>\n", encoding="utf-8")
        (rdir / "version.json").write_text(json.dumps({"build": build_id}) + "\n", encoding="utf-8")
    web_cur = repo / "web" / "releases" / "current"
    os.symlink("rel-b3b", web_cur)

    # AlphaEngine shared asset paths
    ae_cache_dir = home / "Library" / "Caches" / "dalton-researchdata-bridge"
    ae_cache_dir.mkdir(parents=True)
    ae_cache_db = ae_cache_dir / "alphaengine_search_cache.sqlite3"
    ae_cache_db.write_bytes(b"sqlite-test-placeholder")
    ae_usage_dir = home / ".cache" / "dalton"
    ae_usage_dir.mkdir(parents=True)
    ae_usage_json = ae_usage_dir / "bridge-usage.json"
    ae_usage_json.write_text("{}\n", encoding="utf-8")
    ae_logs_dir = home / "Library" / "Logs"
    ae_logs_dir.mkdir(parents=True)
    ae_usage_jsonl = ae_logs_dir / "alphaengine_usage.jsonl"
    ae_query_log_dir = ae_logs_dir / "alphaengine_search_queries"
    ae_query_log_dir.mkdir(parents=True)

    # Secrets (synthetic)
    bridge_tok = "syn-bridge-tok-001"
    bridge_admin_tok = "syn-bridge-admin-002"
    rh_tok = "syn-rh-tok-003"
    rh_admin_tok = "syn-rh-admin-004"
    svc_tok = "syn-internal-svc-005"

    repo_env = repo / ".env"
    repo_env.write_text(
        f"APP_ENV=dalton\n"
        f"DALTON_ENABLED=true\n"
        f"DALTON_RESEARCH_HOST_URL=http://host.docker.internal:8951\n"
        f"DALTON_BATCH4_CONNECTORS_ENABLED=false\n"
        f"DALTON_BRIDGE_MCP_MODE=full\n"
        f"INTERNAL_SERVICE_TOKEN={svc_tok}\n",
        encoding="utf-8",
    )
    repo_env.chmod(0o600)

    cfg_dir = home / ".config" / "dalton"
    cfg_dir.mkdir(parents=True)
    ae_lines = (
        f"DALTON_ALPHAENGINE_CACHE_DB={ae_cache_db}\n"
        f"DALTON_BRIDGE_USAGE_FILE={ae_usage_json}\n"
        f"DALTON_ALPHAENGINE_USAGE_FILE={ae_usage_jsonl}\n"
        f"DALTON_ALPHAENGINE_QUERY_LOG_DIR={ae_query_log_dir}\n"
    )
    bridge_env = cfg_dir / "researchdata-bridge.env"
    bridge_env.write_text(
        f"DALTON_BRIDGE_TOKEN={bridge_tok}\n"
        f"DALTON_BRIDGE_ADMIN_TOKEN={bridge_admin_tok}\n"
        f"DALTON_RESEARCH_HOST_TOKEN={rh_tok}\n"
        f"DALTON_GUIDEPOINT_MCP_URL=http://127.0.0.1:8951/mcp/guidepoint\n"
        + ae_lines,
        encoding="utf-8",
    )
    bridge_env.chmod(0o600)

    rh_env = cfg_dir / "research-host.env"
    rh_env.write_text(
        f"DALTON_RESEARCH_HOST_TOKEN={rh_tok}\n"
        f"DALTON_RESEARCH_ADMIN_TOKEN={rh_admin_tok}\n"
        f"DALTON_BRIDGE_TOKEN={bridge_tok}\n"
        f"GUIDEPOINT_CLIENT_ID=syn-cid\n"
        f"GUIDEPOINT_CLIENT_SECRET=syn-csec\n"
        + ae_lines,
        encoding="utf-8",
    )
    rh_env.chmod(0o600)

    research_home = home / "Library" / "Application Support" / "Everflow" / "research"
    gp_cfg_dir = research_home / "config"
    gp_cfg_dir.mkdir(parents=True)
    gp_env = gp_cfg_dir / "guidepoint_mcp.env"
    gp_env.write_text("GUIDEPOINT_CLIENT_ID=syn-cid\nGUIDEPOINT_CLIENT_SECRET=syn-csec\n", encoding="utf-8")
    gp_env.chmod(0o600)

    now_ts = int(time.time())
    tokens_file = gp_cfg_dir / "guidepoint_mcp_tokens.json"
    tokens_file.write_text(
        json.dumps(
            {
                "access_token": "gp-tok-before",
                "refresh_token": "gp-ref-before",
                "obtained_at": now_ts - 50,
                "expires_in": 600,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    tokens_file.chmod(0o600)

    journal_file = cutover_dir / "handoff-journal.json"
    journal_file.write_text(
        json.dumps(
            {
                "operation": "b3b_steady",
                "target_owner": "research_host_8951",
                "alphaengine_target_owner": "legacy_bridge_8960",
                "completed": True,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    journal_file.chmod(0o600)

    baseline_file = cutover_dir / "baseline-snapshot.json"
    baseline_file.write_text(
        json.dumps(
            {
                "active_batch": "b3b",
                "rollback_snapshot_dir": None,
                "pending_transition": None,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    baseline_file.chmod(0o600)

    short_obs_file = repo / "var" / "dalton" / "short_observation_metrics.json"
    short_obs_file.write_text(json.dumps(_make_passing_short_obs(), indent=2) + "\n", encoding="utf-8")

    mig_mod = _load_module("dalton_migrate_b4_harness_helper", MIGRATE_B4_PY)
    _orig_inst = "Use tools.researchdata.research(route='alphaengine') to search reports."
    _tgt_inst = "Use tools.dalton_alphaengine.search_library() to search reports."
    _skip_inst = "Check calendar events."
    _plan_payload: dict[str, Any] = {
        "schema_version": 1,
        "plan_id": "plan-b4-001",
        "rows": [
            {
                "automation_id": "auto-1",
                "user_id": "user-b4-1",
                "workspace_id": "ws-b4-1",
                "name": "auto-alphaengine",
                "decision": "apply",
                "original_instruction": _orig_inst,
                "original_additional_context": None,
                "original_instruction_sha256": mig_mod.instruction_sha256(_orig_inst),
                "original_additional_context_sha256": mig_mod.additional_context_sha256(None),
                "target_instruction": _tgt_inst,
                "target_additional_context": None,
                "target_instruction_sha256": mig_mod.instruction_sha256(_tgt_inst),
                "target_additional_context_sha256": mig_mod.additional_context_sha256(None),
            },
            {
                "automation_id": "auto-2",
                "user_id": "user-b4-1",
                "workspace_id": "ws-b4-1",
                "name": "auto-calendar",
                "decision": "skip",
                "original_instruction": _skip_inst,
                "original_additional_context": None,
                "original_instruction_sha256": mig_mod.instruction_sha256(_skip_inst),
                "original_additional_context_sha256": mig_mod.additional_context_sha256(None),
                "target_instruction": _skip_inst,
                "target_additional_context": None,
                "target_instruction_sha256": mig_mod.instruction_sha256(_skip_inst),
                "target_additional_context_sha256": mig_mod.additional_context_sha256(None),
            },
        ],
    }
    _plan_payload["plan_sha256"] = mig_mod.compute_plan_sha256(_plan_payload)
    plan_file = cutover_dir / "b4-automations-plan.json"
    plan_file.write_text(json.dumps(_plan_payload, indent=2) + "\n", encoding="utf-8")
    plan_file.chmod(0o600)

    plist_dir = home / "Library" / "LaunchAgents"
    # In b3b_steady, proxy plist is ABSENT; bridge and research-host plists are PRESENT
    bridge_plist = _make_plist(
        plist_dir / "com.dalton.researchdata-bridge.plist",
        "com.dalton.researchdata-bridge",
        {
            "DALTON_REPO_ENV_FILE": str(repo_env),
            "DALTON_BRIDGE_ENV_FILE": str(bridge_env),
            "DALTON_GUIDEPOINT_OWNERSHIP_FILE": str(journal_file),
        },
    )
    rh_plist = _make_plist(
        plist_dir / "com.dalton.research-host.plist",
        "com.dalton.research-host",
        {
            "DALTON_REPO_ENV_FILE": str(repo_env),
            "DALTON_RESEARCH_HOST_ENV_FILE": str(rh_env),
            "DALTON_GUIDEPOINT_OWNERSHIP_FILE": str(journal_file),
            "GUIDEPOINT_TOKENS_FILE": str(tokens_file),
            "GUIDEPOINT_ENV_FILE": str(gp_env),
            "DALTON_RESEARCH_HOME": str(research_home),
        },
    )

    adm_file = repo / "var" / "dalton" / "maintenance-admission.json"
    adm_file.write_text(
        json.dumps(
            {
                "version": 1,
                "revision": 1,
                "paused": False,
                "pause_host_direct": False,
                "allow_workspace_ids": [],
                "reason": "normal",
                "operation": "",
                "rehearsal_keep_paused_until": None,
                "updated_at": "2026-11-28T00:00:00+00:00",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    ae_lock_file = ae_cache_db.parent / ".alphaengine.owner.lock"
    ingest_data_root = tmp_path / "ingest_data_root"
    ingest_data_root.mkdir(parents=True)
    _TRACKED_STATE_FILES.append(state_file)

    ae_lock_holder_bin = _write_exec(
        bin_dir / "ae_lock_holder.py",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import fcntl, json, os, signal, sys, time
            from pathlib import Path

            lock_path = Path(sys.argv[1])
            service = sys.argv[2]
            ready_file = Path(sys.argv[3]) if len(sys.argv) > 3 else None
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            if service == "__CORRUPT__":
                os.write(fd, b"{{not-json")
            elif service == "__EMPTY__":
                pass
            else:
                payload = json.dumps({{"service": service, "pid": os.getpid()}}) + "\\n"
                os.write(fd, payload.encode("utf-8"))
            os.fsync(fd)
            if ready_file is not None:
                ready_file.write_text(str(os.getpid()), encoding="utf-8")

            running = True
            def _stop(_sig, _frm):
                global running
                running = False
            signal.signal(signal.SIGTERM, _stop)
            signal.signal(signal.SIGINT, _stop)
            deadline = time.monotonic() + 60.0
            while running and time.monotonic() < deadline:
                time.sleep(0.05)
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)
            """
        ),
    )

    def _set_ae_lock(service: str | None) -> int | None:
        st_cur = json.loads(state_file.read_text(encoding="utf-8"))
        _kill_pid_quiet(st_cur.get("lock_holder_pid"))
        st_cur["lock_holder_pid"] = None
        if not service or service == "none":
            st_cur["ae_holder"] = "none"
            state_file.write_text(json.dumps(st_cur, indent=2), encoding="utf-8")
            return None
        ready_p = tmp_path / f".lock_ready_{os.getpid()}_{time.time_ns()}"
        proc = subprocess.Popen(
            [str(ae_lock_holder_bin), str(ae_lock_file), service, str(ready_p)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        deadline = time.monotonic() + 5.0
        while not ready_p.is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready_p.is_file(), f"ae_lock_holder failed to acquire lock for {service}"
        ready_p.unlink(missing_ok=True)
        st_cur["lock_holder_pid"] = proc.pid
        if service in ("legacy_bridge_8960", "research_host_8951"):
            st_cur["ae_holder"] = service
        state_file.write_text(json.dumps(st_cur, indent=2), encoding="utf-8")
        return proc.pid

    initial_state: dict[str, Any] = {
        "loaded": {
            "com.dalton.researchdata-bridge": str(bridge_plist),
            "com.dalton.research-host": str(rh_plist),
        },
        "ae_holder": "legacy_bridge_8960",
        "lock_holder_pid": None,
        "bridge_mcp_mode": "full",
        "bridge_draining": False,
        "bridge_sealed": False,
        "rh_draining": False,
        "rh_sealed": False,
        "gp_refreshed": False,
        "backend_running": True,
        "recreate_services": [],
        "stopped_sandboxes": [],
        "active_sandboxes": ["sbx-111"],
        "events": [],
    }
    state_file.write_text(json.dumps(initial_state, indent=2), encoding="utf-8")
    _set_ae_lock("legacy_bridge_8960")

    fake_launchctl = _write_exec(
        bin_dir / "launchctl",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, signal, subprocess, sys, time
            from pathlib import Path

            state_path = Path({str(state_file)!r})
            calls_log = Path({str(calls_log)!r})
            repo_env_path = Path({str(repo_env)!r})
            journal_path = Path({str(journal_file)!r})
            ae_lock_path = Path({str(ae_lock_file)!r})
            ae_holder_bin = {str(ae_lock_holder_bin)!r}
            args = sys.argv[1:]
            with calls_log.open("a", encoding="utf-8") as fh:
                fh.write("launchctl " + " ".join(args) + "\\n")

            state = json.loads(state_path.read_text(encoding="utf-8"))
            loaded = state.setdefault("loaded", {{}})
            events = state.setdefault("events", [])
            cmd = args[0] if args else ""

            def _kill_holder():
                pid = state.get("lock_holder_pid")
                if isinstance(pid, int) and pid > 1:
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
                    dl = time.monotonic() + 2.0
                    while time.monotonic() < dl:
                        try:
                            os.kill(pid, 0)
                        except OSError:
                            break
                        time.sleep(0.02)
                state["lock_holder_pid"] = None

            def _spawn_holder(svc: str):
                _kill_holder()
                rdy = ae_lock_path.parent / f".rdy_{{os.getpid()}}_{{time.time_ns()}}"
                p = subprocess.Popen(
                    [ae_holder_bin, str(ae_lock_path), svc, str(rdy)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                dl = time.monotonic() + 5.0
                while not rdy.is_file() and time.monotonic() < dl:
                    time.sleep(0.02)
                try:
                    rdy.unlink()
                except OSError:
                    pass
                state["lock_holder_pid"] = p.pid

            if cmd == "getenv":
                key = args[1] if len(args) > 1 else ""
                err_msg = os.environ.get("FAKE_LAUNCHCTL_GETENV_ERR", "")
                if err_msg:
                    sys.stderr.write(err_msg + "\\n")
                    sys.exit(1)
                fk = os.environ.get("FAKE_LAUNCHCTL_GETENV_KEY", "")
                fv = os.environ.get("FAKE_LAUNCHCTL_GETENV_VAL", "")
                if fk and key == fk:
                    print(fv)
                    sys.exit(0)
                # Faithfully reproduce macOS launchctl getenv returning non-zero with empty output for unset keys
                sys.exit(1)
            if cmd == "list":
                print("PID\\tStatus\\tLabel")
                for idx, lbl in enumerate(sorted(loaded.keys()), start=2001):
                    print(f"{{idx}}\\t0\\t{{lbl}}")
                sys.exit(0)
            if cmd == "print":
                target = args[1] if len(args) > 1 else ""
                lbl = target.split("/")[-1]
                if lbl in loaded:
                    print(f"service {{lbl}} = active")
                    sys.exit(0)
                sys.exit(113)
            if cmd == "bootout":
                target = args[1] if len(args) > 1 else ""
                lbl = target.split("/")[-1]
                if len(args) > 2 and "/" not in target:
                    lbl = Path(args[2]).stem
                events.append(f"bootout:{{lbl}}")
                loaded.pop(lbl, None)
                if lbl == "com.dalton.research-host":
                    state["rh_draining"] = False
                    state["rh_sealed"] = False
                    if state.get("ae_holder") == "research_host_8951":
                        _kill_holder()
                        state["ae_holder"] = "none"
                if lbl == "com.dalton.researchdata-bridge":
                    state["bridge_draining"] = False
                    state["bridge_sealed"] = False
                    if state.get("ae_holder") == "legacy_bridge_8960":
                        _kill_holder()
                        state["ae_holder"] = "none"
                state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                sys.exit(0)
            if cmd == "bootstrap":
                plist_p = args[2] if len(args) > 2 else ""
                lbl = Path(plist_p).stem if plist_p else ""
                events.append(f"bootstrap:{{lbl}}")
                loaded[lbl] = plist_p
                env_map = {{}}
                if repo_env_path.is_file():
                    for ln in repo_env_path.read_text(encoding="utf-8").splitlines():
                        if "=" in ln and not ln.strip().startswith("#"):
                            k, v = ln.split("=", 1)
                            env_map[k.strip()] = v.strip()
                j_owner = "legacy_bridge_8960"
                if journal_path.is_file():
                    try:
                        jd = json.loads(journal_path.read_text(encoding="utf-8"))
                        if jd.get("alphaengine_target_owner"):
                            j_owner = jd["alphaengine_target_owner"]
                    except Exception:
                        pass
                if lbl == "com.dalton.research-host":
                    state["rh_draining"] = False
                    state["rh_sealed"] = False
                    if j_owner == "research_host_8951":
                        _spawn_holder("research_host_8951")
                        state["ae_holder"] = "research_host_8951"
                if lbl == "com.dalton.researchdata-bridge":
                    state["bridge_draining"] = False
                    state["bridge_sealed"] = False
                    state["bridge_mcp_mode"] = env_map.get("DALTON_BRIDGE_MCP_MODE", "full")
                    if j_owner == "legacy_bridge_8960":
                        _spawn_holder("legacy_bridge_8960")
                        state["ae_holder"] = "legacy_bridge_8960"
                state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                sys.exit(0)
            sys.exit(0)
            """
        ),
    )

    fake_docker = _write_exec(
        bin_dir / "docker",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, sys
            from pathlib import Path

            state_path = Path({str(state_file)!r})
            calls_log = Path({str(calls_log)!r})
            adm_path = Path({str(adm_file)!r})
            repo_env_path = Path({str(repo_env)!r})
            args = sys.argv[1:]
            with calls_log.open("a", encoding="utf-8") as fh:
                fh.write("docker " + " ".join(args) + "\\n")

            def _read_repo_svc_tok() -> str:
                if not repo_env_path.is_file():
                    return ""
                for ln in repo_env_path.read_text(encoding="utf-8").splitlines():
                    ln = ln.strip()
                    if ln.startswith("INTERNAL_SERVICE_TOKEN="):
                        return ln.split("=", 1)[1].strip().strip('"').strip("'")
                return ""

            state = json.loads(state_path.read_text(encoding="utf-8"))
            events = state.setdefault("events", [])
            if args and args[0] == "compose":
                if "up" in args:
                    svcs = [a for a in args if a in ("backend", "edge")]
                    state.setdefault("recreate_services", []).append(svcs)
                    events.append("docker_recreate:" + ",".join(svcs))
                    if "backend" in svcs and "backend_service_token" in state:
                        state["backend_service_token"] = _read_repo_svc_tok()
                    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                sys.exit(0)
            if args and args[0] == "ps":
                if os.environ.get("FAKE_DOCKER_PS_FAIL") == "1":
                    sys.stderr.write("Cannot connect to the Docker daemon\\n")
                    sys.exit(1)
                for sbx in state.get("active_sandboxes", []):
                    print(sbx)
                sys.exit(0)
            if args and args[0] == "stop":
                stopped = args[1:]
                state.setdefault("stopped_sandboxes", []).extend(stopped)
                state["active_sandboxes"] = [s for s in state.get("active_sandboxes", []) if s not in stopped]
                events.append("docker_stop_sandboxes:" + ",".join(stopped))
                state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                sys.exit(0)
            if args and args[0] == "exec":
                # gate-verify reads /app/var/dalton/maintenance-admission.json inside container
                if "cat" in args and any("maintenance-admission.json" in a for a in args):
                    print(adm_path.read_text(encoding="utf-8"))
                    sys.exit(0)
                if "printenv" in args and "INTERNAL_SERVICE_TOKEN" in args:
                    tok = state.get("backend_service_token") or _read_repo_svc_tok()
                    if tok:
                        print(tok)
                        sys.exit(0)
                    sys.exit(1)
                sys.exit(0)
            if args and args[0] == "inspect":
                if any(".Config.Env" in a for a in args):
                    tok = state.get("backend_service_token") or _read_repo_svc_tok()
                    print(f"INTERNAL_SERVICE_TOKEN={{tok}}")
                    sys.exit(0)
                print("true")
                sys.exit(0)
            sys.exit(0)
            """
        ),
    )

    fake_curl = _write_exec(
        bin_dir / "curl",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, sys, time
            from pathlib import Path

            state_path = Path({str(state_file)!r})
            calls_log = Path({str(calls_log)!r})
            adm_path = Path({str(adm_file)!r})
            web_cur = Path({str(web_cur)!r})
            tokens_path = Path({str(tokens_file)!r})
            ae_cache_db = Path({str(ae_cache_db)!r})
            ingest_root = Path({str(ingest_data_root)!r})
            repo_src_root = {str(REPO_ROOT)!r}
            if repo_src_root not in sys.path:
                sys.path.insert(0, repo_src_root)

            def _run_real_wiki_ingest(req_obj: dict):
                from src.dalton.research_host.wiki_store import OpenWikiStore
                return OpenWikiStore(ingest_root)._ingest_sync(req_obj)

            def _run_real_sales_note_ingest(req_obj: dict):
                from scripts.dalton.research_runtime.host_connectors.library_connectors import MarketDigestPartitionStore
                return MarketDigestPartitionStore(ingest_root)._ingest_sales_note_sync(req_obj)

            def _run_real_ai_finance_prepare_parse(req_obj: dict):
                from scripts.dalton import ai_finance_access
                return ai_finance_access.parse_prepare_request(req_obj)

            args = sys.argv[1:]
            method = "GET"
            url = ""
            write_fmt = ""
            data_str = ""
            out_file = ""
            hdr_dump = ""
            headers = {{}}
            i = 0
            while i < len(args):
                a = args[i]
                if a in ("-X", "--request"):
                    method = args[i + 1].upper(); i += 2
                elif a in ("-w", "--write-out"):
                    write_fmt = args[i + 1]; i += 2
                elif a in ("-o", "--output"):
                    out_file = args[i + 1]; i += 2
                elif a in ("-D", "--dump-header"):
                    hdr_dump = args[i + 1]; i += 2
                elif a in ("--data-binary", "-d", "--data"):
                    data_str = args[i + 1]; i += 2
                elif a == "-K":
                    cfg_arg = args[i + 1]
                    cfg_lines = []
                    if cfg_arg == "-":
                        cfg_lines = sys.stdin.read().splitlines()
                    else:
                        cfg_p = Path(cfg_arg)
                        if cfg_p.is_file():
                            cfg_lines = cfg_p.read_text(encoding="utf-8").splitlines()
                    for ln in cfg_lines:
                        if ln.startswith('header = "') and ln.endswith('"'):
                            hv = ln[len('header = "'):-1]
                            if ":" in hv:
                                hk, hval = hv.split(":", 1)
                                headers[hk.strip().lower()] = hval.strip()
                    i += 2
                elif a in ("--max-time", "-m", "-H", "--header"):
                    if a in ("-H", "--header") and ":" in args[i + 1]:
                        hk, hval = args[i + 1].split(":", 1)
                        headers[hk.strip().lower()] = hval.strip()
                    i += 2
                elif a.startswith("http://") or a.startswith("https://"):
                    url = a; i += 1
                else:
                    i += 1

            with calls_log.open("a", encoding="utf-8") as fh:
                fh.write(f"curl {{method}} {{url}}\\n")

            state = json.loads(state_path.read_text(encoding="utf-8"))
            loaded = state.get("loaded", {{}})
            events = state.setdefault("events", [])

            def emit(code: int, payload):
                if hdr_dump:
                    Path(hdr_dump).write_text(f"HTTP/1.1 {{code}} OK\\r\\nContent-Type: application/json\\r\\n\\r\\n", encoding="utf-8")
                body_text = json.dumps(payload, ensure_ascii=False) if isinstance(payload, (dict, list)) else str(payload)
                if out_file and out_file != "/dev/null":
                    Path(out_file).write_text(body_text, encoding="utf-8")
                elif out_file != "/dev/null":
                    sys.stdout.write(body_text)
                if write_fmt:
                    sys.stdout.write(write_fmt.replace("%{{http_code}}", str(code)).replace("\\\\n", "\\n"))
                sys.exit(0)

            def fail_conn():
                if write_fmt:
                    sys.stdout.write(write_fmt.replace("%{{http_code}}", "000").replace("\\\\n", "\\n"))
                sys.exit(7)

            # :8088 frontend /version.json
            if ":8088/version.json" in url:
                override_build = os.environ.get("FAKE_LIVE_EDGE_BUILD", "")
                if override_build:
                    emit(200, {{"build": override_build}})
                vj = json.loads((web_cur.resolve() / "version.json").read_text(encoding="utf-8"))
                emit(200, vj)

            # :8000 backend health & admission probe
            if ":8000/health" in url:
                emit(200, {{"status": "ok"}})
            if ":8000/" in url:
                if os.environ.get("FAKE_BACKEND_REJECT_GATE_VERIFY") == "1":
                    emit(401, {{"detail": "unauthorized"}})
                req_tok = state.get("backend_service_token")
                if req_tok and headers.get("x-service-token") != req_tok:
                    events.append("backend_401")
                    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                    emit(401, {{"detail": "unauthorized"}})
                adm = json.loads(adm_path.read_text(encoding="utf-8"))
                paused = adm.get("paused") is True
                rev = adm.get("revision", 0)
                if paused:
                    emit(503, {{"detail": {{"error_code": "maintenance_in_progress", "revision": rev}}}})
                emit(200, {{"ok": True, "admitted": True, "revision": rev}})

            # :8951 research-host
            if ":8951/" in url:
                if "com.dalton.research-host" not in loaded:
                    fail_conn()
                if url.endswith("/admin/health"):
                    if headers.get("authorization") != f"Bearer {rh_admin_tok}":
                        emit(401, {{"ok": False, "error": "Unauthorized"}})
                    if os.environ.get("FAKE_HEALTHZ_TIMEOUT_8951") == "1":
                        fail_conn()
                    ae_held = state.get("ae_holder") == "research_host_8951"
                    emit(200, {{
                        "ok": True,
                        "draining": bool(state.get("rh_draining")),
                        "in_flight": 0,
                        "probes": {{
                            "guidepoint": {{
                                "owner_lock_held": True,
                                "standby": False,
                                "in_flight": 0,
                                "draining": bool(state.get("rh_draining")),
                            }},
                            "alphaengine": {{
                                "owner_lock_held": ae_held,
                                "standby": not ae_held,
                                "draining": bool(state.get("rh_draining")),
                                "sealed": bool(state.get("rh_sealed")),
                            }},
                        }},
                    }})
                if url.endswith("/healthz"):
                    if os.environ.get("FAKE_HEALTHZ_TIMEOUT_8951") == "1":
                        fail_conn()
                    emit(200, {{
                        "ok": True,
                        "draining": bool(state.get("rh_draining")),
                        "in_flight": 0,
                    }})
                if url.endswith("/admin/drain"):
                    if method == "POST":
                        state["rh_draining"] = True
                        events.append("drain:8951")
                        state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                    emit(200, {{"ok": True, "draining": bool(state.get("rh_draining")), "in_flight": 0}})
                if url.endswith("/admin/alphaengine/prepare-handoff"):
                    events.append("prepare_handoff:8951")
                    if os.environ.get("FAKE_PREPARE_BUSY_8951") == "1":
                        state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                        emit(409, {{
                            "ok": False,
                            "handoff_ready": False,
                            "status": "wal_checkpoint_busy",
                            "wal_checkpoint_busy": 1,
                            "usage_synced": True,
                        }})
                    req = json.loads(data_str) if data_str else {{}}
                    op_id = req.get("operation_id") or "op-test"
                    state["rh_draining"] = True
                    state["rh_sealed"] = True
                    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                    receipt = {{
                        "operation_id": op_id,
                        "holder": "research_host_8951",
                        "sealed": True,
                        "consumed": False,
                        "wal_checkpoint_busy": 0,
                        "usage_synced": True,
                    }}
                    rcpt_path = ae_cache_db.parent / ".alphaengine.handoff-receipt.json"
                    rcpt_mode = os.environ.get("FAKE_RECEIPT_MODE", "valid")
                    if rcpt_mode == "missing":
                        rcpt_path.unlink(missing_ok=True)
                    elif rcpt_mode == "corrupt":
                        rcpt_path.write_text("{{corrupt-json", encoding="utf-8")
                    elif rcpt_mode == "op_id_mismatch":
                        bad_r = dict(receipt, operation_id="different-op-id")
                        rcpt_path.write_text(json.dumps(bad_r), encoding="utf-8")
                    else:
                        rcpt_path.write_text(json.dumps(receipt), encoding="utf-8")
                    emit(200, {{
                        "ok": True,
                        "handoff_ready": True,
                        "alphaengine_bg_tasks": 0,
                        "alphaengine_active_write_threads": 0,
                        "tmp_files_count": 0,
                        **receipt,
                    }})
                if "/mcp/guidepoint" in url:
                    # Simulate TTL<=60s controlled refresh persisting fresh token
                    tok_obj = json.loads(tokens_path.read_text(encoding="utf-8"))
                    if (tok_obj.get("obtained_at", 0) + tok_obj.get("expires_in", 0) - time.time()) <= 60:
                        tok_obj["access_token"] = "gp-tok-refreshed-controlled"
                        tok_obj["refresh_token"] = "gp-ref-refreshed-controlled"
                        tok_obj["obtained_at"] = int(time.time())
                        tok_obj["expires_in"] = 3600
                        tokens_path.write_text(json.dumps(tok_obj) + "\\n", encoding="utf-8")
                        state["gp_refreshed"] = True
                        events.append("gp_controlled_refresh:8951")
                        state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                    emit(200, {{"jsonrpc": "2.0", "id": 1, "result": {{"content": [{{"type": "text", "text": json.dumps({{"ok": True, "_sources": [{{"document_id": "gp-1", "identity": "expert", "publisher": "GP"}}]}})}}]}}}})
                if "/mcp/" in url:
                    emit(200, {{"jsonrpc": "2.0", "id": 1, "result": {{"content": [{{"type": "text", "text": json.dumps({{"ok": True, "_sources": [{{"document_id": "doc-1", "identity": "internal_note"}}]}})}}]}}}})
                if "/ingest/wiki" in url:
                    if os.environ.get("FAKE_INGEST_BROKEN") == "1":
                        emit(500, {{"ok": False, "error": "ingest_down"}})
                    req = json.loads(data_str) if data_str else {{}}
                    events.append("ingest_8951:wiki")
                    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                    sc, pl = _run_real_wiki_ingest(req)
                    emit(sc, pl)
                if "/ingest/sales-notes" in url:
                    if os.environ.get("FAKE_INGEST_BROKEN") == "1":
                        emit(500, {{"ok": False, "error": "ingest_down"}})
                    req = json.loads(data_str) if data_str else {{}}
                    events.append("ingest_8951:sales-notes")
                    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                    sc, pl = _run_real_sales_note_ingest(req)
                    emit(sc, pl)

            # :8950 standalone alphaengine-mcp (read-only tools/list capability check)
            if ":8950/" in url:
                if os.environ.get("FAKE_AE_MCP_DOWN_8950") == "1":
                    fail_conn()
                req = json.loads(data_str) if data_str else {{}}
                if req.get("method") == "tools/list":
                    events.append("ae_mcp_tools_list:8950")
                    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                    auth_props = (
                        {{}}
                        if os.environ.get("FAKE_AE_MCP_OUTDATED_8950") == "1"
                        else {{"read_only": {{"type": "boolean"}}}}
                    )
                    emit(200, {{
                        "jsonrpc": "2.0",
                        "id": req.get("id", 1),
                        "result": {{
                            "tools": [
                                {{
                                    "name": "auth_status",
                                    "inputSchema": {{
                                        "type": "object",
                                        "properties": auth_props,
                                    }},
                                }}
                            ]
                        }},
                    }})
                emit(400, {{"error": "unexpected_8950_call"}})

            # :8960 legacy bridge
            if ":8960/" in url:
                if "com.dalton.researchdata-bridge" not in loaded:
                    fail_conn()
                if url.endswith("/healthz"):
                    if os.environ.get("FAKE_HEALTHZ_TIMEOUT_8960") == "1":
                        fail_conn()
                    ae_held = state.get("ae_holder") == "legacy_bridge_8960"
                    emit(200, {{
                        "ok": True,
                        "boot_id": state.get("bridge_boot_id", "boot-b4-01"),
                        "draining": bool(state.get("bridge_draining")),
                        "mcp_mode": state.get("bridge_mcp_mode", "full"),
                        "legacy_forwarded_calls_by_route": state.get("bridge_fwd_calls", {{}}),
                        "legacy_forwarded_ingests_by_target": state.get(
                            "bridge_fwd_ingests",
                            {{"wiki": {{"real": 0, "probe": 0}}, "sales-notes": {{"real": 0, "probe": 0}}}},
                        ),
                        "alphaengine": {{
                            "owner_lock_held": ae_held,
                            "standby": not ae_held,
                            "draining": bool(state.get("bridge_draining")),
                            "sealed": bool(state.get("bridge_sealed")),
                        }},
                    }})
                if url.endswith("/admin/drain"):
                    if method == "POST":
                        state["bridge_draining"] = True
                        events.append("drain:8960")
                        state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                    emit(200, {{
                        "ok": True,
                        "draining": bool(state.get("bridge_draining")),
                        "inflight": 0,
                        "queued": 0,
                        "ingest_inflight": 0,
                    }})
                if url.endswith("/admin/alphaengine/prepare-handoff"):
                    events.append("prepare_handoff:8960")
                    req = json.loads(data_str) if data_str else {{}}
                    op_id = req.get("operation_id") or "op-test"
                    state["bridge_draining"] = True
                    state["bridge_sealed"] = True
                    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                    receipt = {{
                        "operation_id": op_id,
                        "holder": "legacy_bridge_8960",
                        "sealed": True,
                        "consumed": False,
                        "wal_checkpoint_busy": 0,
                        "usage_synced": True,
                    }}
                    rcpt_path = ae_cache_db.parent / ".alphaengine.handoff-receipt.json"
                    rcpt_mode = os.environ.get("FAKE_RECEIPT_MODE", "valid")
                    if rcpt_mode == "missing":
                        rcpt_path.unlink(missing_ok=True)
                    elif rcpt_mode == "corrupt":
                        rcpt_path.write_text("{{corrupt-json", encoding="utf-8")
                    elif rcpt_mode == "op_id_mismatch":
                        bad_r = dict(receipt, operation_id="different-op-id")
                        rcpt_path.write_text(json.dumps(bad_r), encoding="utf-8")
                    else:
                        rcpt_path.write_text(json.dumps(receipt), encoding="utf-8")
                    emit(200, {{
                        "ok": True,
                        "handoff_ready": True,
                        "alphaengine_bg_tasks": 0,
                        "alphaengine_active_write_threads": 0,
                        "tmp_files_count": 0,
                        **receipt,
                    }})
                if url.endswith("/internal/ai-finance/prepare-probe"):
                    events.append("ai_finance_prepare_probe:8960")
                    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                    if os.environ.get("FAKE_AI_FINANCE_PREPARE_PROBE_404") == "1":
                        emit(404, {{"ok": False, "error": "Not Found"}})
                    if os.environ.get("FAKE_AI_FINANCE_BROKEN") == "1":
                        emit(503, {{"ok": False, "probe": True, "code": "config_invalid", "error": "AI-finance config is invalid."}})
                    cur_mode = state.get("bridge_mcp_mode", "full")
                    default_target = "research_host_8951" if cur_mode in ("forward_migrated", "discord_only") else "legacy_bridge_8960"
                    target_val = os.environ.get("FAKE_AI_FINANCE_PROBE_TARGET") or default_target
                    emit(200, {{
                        "ok": True,
                        "code": "ok",
                        "probe": True,
                        "config_loaded": True,
                        "cutover_state": "b4_forwarding" if cur_mode == "forward_migrated" else "b3b_steady",
                        "transport_target": target_val,
                        "auth_status": {{"authenticated": True, "status": "ready"}},
                    }})
                if url.endswith("/internal/ai-finance/prepare"):
                    events.append("ai_finance_prepare:8960")
                    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                    if os.environ.get("FAKE_AI_FINANCE_BROKEN") == "1":
                        emit(503, {{"ok": False, "code": "not_configured", "error": "AI-finance prepare is not configured."}})
                    req = json.loads(data_str) if data_str else {{}}
                    parsed = _run_real_ai_finance_prepare_parse(req)
                    if parsed.get("ok") is not True:
                        emit(400, parsed)
                    emit(409, {{"ok": False, "code": "owner_mismatch", "error": "This batch belongs to another owner."}})
                if "/wiki/ingest" in url:
                    if os.environ.get("FAKE_INGEST_BROKEN") == "1":
                        emit(500, {{"ok": False, "error": "ingest_fwd_down"}})
                    req = json.loads(data_str) if data_str else {{}}
                    events.append("ingest_8960:/wiki/ingest")
                    fwd_map = state.setdefault(
                        "bridge_fwd_ingests",
                        {{"wiki": {{"real": 0, "probe": 0}}, "sales-notes": {{"real": 0, "probe": 0}}}},
                    )
                    is_probe = headers.get("x-dalton-ops-controlled-probe") == "1"
                    drop_attr = os.environ.get("FAKE_BRIDGE_INGEST_DROP_PROBE_ATTR") == "1"
                    if os.environ.get("FAKE_BRIDGE_CONCURRENT_REAL_INGEST") == "1":
                        fwd_map.setdefault("wiki", {{"real": 0, "probe": 0}})["real"] += 1
                    if is_probe and not drop_attr:
                        fwd_map.setdefault("wiki", {{"real": 0, "probe": 0}})["probe"] += 1
                    elif not is_probe:
                        fwd_map.setdefault("wiki", {{"real": 0, "probe": 0}})["real"] += 1
                    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                    sc, pl = _run_real_wiki_ingest(req)
                    if is_probe and not drop_attr and isinstance(pl, dict):
                        pl = dict(pl, controlled_probe=True)
                    emit(sc, pl)
                if "/sales-notes/ingest" in url:
                    if os.environ.get("FAKE_INGEST_BROKEN") == "1":
                        emit(500, {{"ok": False, "error": "ingest_fwd_down"}})
                    req = json.loads(data_str) if data_str else {{}}
                    events.append("ingest_8960:/sales-notes/ingest")
                    fwd_map = state.setdefault(
                        "bridge_fwd_ingests",
                        {{"wiki": {{"real": 0, "probe": 0}}, "sales-notes": {{"real": 0, "probe": 0}}}},
                    )
                    is_probe = headers.get("x-dalton-ops-controlled-probe") == "1"
                    drop_attr = os.environ.get("FAKE_BRIDGE_INGEST_DROP_PROBE_ATTR") == "1"
                    if os.environ.get("FAKE_BRIDGE_CONCURRENT_REAL_INGEST") == "1":
                        fwd_map.setdefault("sales-notes", {{"real": 0, "probe": 0}})["real"] += 1
                    if is_probe and not drop_attr:
                        fwd_map.setdefault("sales-notes", {{"real": 0, "probe": 0}})["probe"] += 1
                    elif not is_probe:
                        fwd_map.setdefault("sales-notes", {{"real": 0, "probe": 0}})["real"] += 1
                    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
                    sc, pl = _run_real_sales_note_ingest(req)
                    if is_probe and not drop_attr and isinstance(pl, dict):
                        pl = dict(pl, controlled_probe=True)
                    emit(sc, pl)
                if "/mcp" in url:
                    req = json.loads(data_str) if data_str else {{}}
                    t_name = ((req.get("params") or {{}}).get("name")) or ""
                    if t_name == "catalog" and state.get("bridge_mcp_mode") == "forward_migrated":
                        emit(200, {{"jsonrpc": "2.0", "id": 1, "result": {{"isError": True, "content": [{{"type": "text", "text": json.dumps({{"ok": False, "error_code": "route_migrated"}})}}]}}}})
                    emit(200, {{"jsonrpc": "2.0", "id": 1, "result": {{"content": [{{"type": "text", "text": json.dumps({{"ok": True, "_declared_sources": [{{"document_id": "ae-1", "identity": "broker_report"}}], "_sources": [{{"document_id": "ae-1"}}]}})}}]}}}})

            emit(404, {{"error": "unhandled fake url", "url": url}})
            """
        ),
    )

    fake_ps = _write_exec(
        bin_dir / "ps",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, sys
            from pathlib import Path
            state = json.loads(Path({str(state_file)!r}).read_text(encoding="utf-8"))
            loaded = state.get("loaded", {{}})
            if "com.dalton.research-host" in loaded:
                print("2002 /repo/.venv/bin/python -m src.dalton.research_host")
            if "com.dalton.researchdata-bridge" in loaded:
                print("2003 /repo/.venv/bin/python /repo/scripts/dalton/researchdata_bridge.py")
            sys.exit(0)
            """
        ),
    )

    fake_migrate_b4 = _write_exec(
        bin_dir / "fake_migrate_b4.py",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, sys
            from pathlib import Path
            Path({str(migrate_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
            if "--verify-unapplied" in sys.argv[1:]:
                if os.environ.get("FAKE_MIGRATE_VERIFY_UNAPPLIED_FAIL") == "1":
                    print(json.dumps({{"ok": False, "mode": "verify_unapplied", "unapplied": False}}))
                    sys.exit(1)
                print(json.dumps({{"ok": True, "mode": "verify_unapplied", "unapplied": True}}))
                sys.exit(0)
            print(json.dumps({{"ok": True, "restored_rows": ["auto-1"]}}))
            """
        ),
    )

    env = os.environ.copy()
    env.update(
        {
            "DALTON_REPO_ROOT": str(repo),
            "DALTON_HOME": str(home),
            "DALTON_PYTHON_BIN": sys.executable,
            "DALTON_LAUNCHD_UID": "501",
            "DALTON_LAUNCH_AGENTS_DIR": str(plist_dir),
            "DALTON_REPO_ENV_FILE": str(repo_env),
            "DALTON_BRIDGE_ENV_FILE": str(bridge_env),
            "DALTON_RESEARCH_HOST_ENV_FILE": str(rh_env),
            "DALTON_GUIDEPOINT_OWNERSHIP_FILE": str(journal_file),
            "LAUNCHCTL_BIN": str(fake_launchctl),
            "DOCKER_BIN": str(fake_docker),
            "CURL_BIN": str(fake_curl),
            "PS_BIN": str(fake_ps),
            "DALTON_MIGRATE_B4_BIN": str(fake_migrate_b4),
            "DALTON_ROLLBACK_IDLE_WAIT_S": "5",
            "DALTON_ROLLBACK_SERVICE_TIMEOUT_S": "5",
            "DALTON_ROLLBACK_BRIDGE_DRAIN_TIMEOUT_S": "5",
            "DALTON_ROLLBACK_HANDOFF_TIMEOUT_S": "5",
            "DALTON_ROLLBACK_GATE_VERIFY_TIMEOUT_S": "5",
            "DALTON_ROLLBACK_PROBE_TIMEOUT_S": "5",
            "DALTON_ROLLBACK_PROBE_RETRIES": "1",
        }
    )

    return {
        "repo": repo,
        "home": home,
        "cutover_dir": cutover_dir,
        "repo_env": repo_env,
        "bridge_env": bridge_env,
        "rh_env": rh_env,
        "gp_env": gp_env,
        "tokens_file": tokens_file,
        "journal_file": journal_file,
        "baseline_file": baseline_file,
        "short_obs_file": short_obs_file,
        "plan_file": plan_file,
        "plist_dir": plist_dir,
        "bridge_plist": bridge_plist,
        "rh_plist": rh_plist,
        "web_cur": web_cur,
        "adm_file": adm_file,
        "ae_cache_db": ae_cache_db,
        "ae_lock_file": ae_lock_file,
        "ingest_data_root": ingest_data_root,
        "set_ae_lock": _set_ae_lock,
        "state_file": state_file,
        "calls_log": calls_log,
        "migrate_log": migrate_log,
        "env": env,
    }


def _create_b4_pre_snapshot(h: dict[str, Any]) -> Path:
    r = subprocess.run(
        ["/bin/bash", str(SNAPSHOT_SH), "--stage", "b4_pre", "--label", "b4-cutover", "--print-path"],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    snap = Path(r.stdout.strip())
    assert snap.is_dir()
    return snap


def _set_b4_steady_state(
    h: dict[str, Any],
    snap: Path,
    *,
    op_id: str = "sw4-steady-001",
    journal_extra: dict[str, Any] | None = None,
) -> None:
    """Write consistent completed B4 steady state into baseline-snapshot.json & handoff-journal.json."""
    h["baseline_file"].write_text(
        json.dumps({"active_batch": "b4", "rollback_snapshot_dir": str(snap), "pending_transition": None}),
        encoding="utf-8",
    )
    j = {
        "operation": "switch_b4",
        "operation_id": op_id,
        "snapshot_dir": str(snap),
        "phase": "completed",
        "completed": True,
        "target_owner": "research_host_8951",
        "alphaengine_target_owner": "research_host_8951",
    }
    if journal_extra:
        j.update(journal_extra)
    h["journal_file"].write_text(json.dumps(j, indent=2) + "\n", encoding="utf-8")


def _write_valid_migration_archive(archive_path: Path, plan_paths: list[Path]) -> dict[str, Any]:
    """Generate a cryptographically valid migration archive matching one or more reviewed plans."""
    mig_mod = _load_module("dalton_migrate_b4_arch_helper", MIGRATE_B4_PY)
    plans = [json.loads(p.read_text(encoding="utf-8")) for p in plan_paths]
    assert plans
    plan_id = str(plans[0]["plan_id"])
    plan_shas = [str(p.get("plan_sha256") or mig_mod.compute_plan_sha256(p)) for p in plans]
    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for p in plans:
        for r in p.get("rows", []):
            if r.get("decision") != "apply":
                continue
            aid = str(r["automation_id"])
            if aid in seen_ids:
                continue
            seen_ids.add(aid)
            rows.append(
                {
                    "plan_id": plan_id,
                    "automation_id": aid,
                    "user_id": r["user_id"],
                    "workspace_id": r.get("workspace_id"),
                    "name": r.get("name", ""),
                    "pre_config_version": 1,
                    "pre_active_version": 1,
                    "pre_audit_history": [],
                    "original_instruction": r["original_instruction"],
                    "original_instruction_sha256": r["original_instruction_sha256"],
                    "original_additional_context": r.get("original_additional_context"),
                    "original_additional_context_sha256": r["original_additional_context_sha256"],
                    "target_instruction": r["target_instruction"],
                    "target_instruction_sha256": r["target_instruction_sha256"],
                    "target_additional_context": r.get("target_additional_context"),
                    "target_additional_context_sha256": r["target_additional_context_sha256"],
                }
            )
    payload: dict[str, Any] = {
        "schema_version": 1,
        "plan_id": plan_id,
        "plan_sha256": plan_shas[-1],
        "merged_plan_sha256s": sorted(set(plan_shas)),
        "archived_at": "2026-11-30T00:00:00+00:00",
        "rows": rows,
        "skipped_drifted_ids": [],
        "record_set_sha256": mig_mod.compute_record_set_sha256(plan_id, rows),
    }
    payload["archive_sha256"] = mig_mod.compute_archive_sha256(payload)
    archive_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload


# ---------------------------------------------------------------------------
# 1. --batch4 read-only preflight & b4_pre snapshot / restore contract
# ---------------------------------------------------------------------------


def test_preflight_batch4_passes_readonly_with_valid_b3b_steady_state(tmp_path: Path) -> None:
    h = _build_b4_harness(tmp_path)
    before_journal = h["journal_file"].read_bytes()
    before_baseline = h["baseline_file"].read_bytes()

    r = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "--batch4",
            "--repo",
            str(h["repo"]),
            "--home",
            str(h["home"]),
            "--plan-file",
            str(h["plan_file"]),
            "--short-observation-file",
            str(h["short_obs_file"]),
            "--report-json",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    report = json.loads(r.stdout)
    assert report["mode"] == "batch4"
    assert report["ok"] is True
    by_name = {c["check"]: c for c in report["checks"]}
    assert set(by_name.keys()) == {
        "short_observation_metrics",
        "alphaengine_owner_lock_8960",
        "two_sided_alphaengine_paths",
        "web_releases_current_and_live_tag",
        "automation_migration_plan",
        "cutover_mode_and_env_conflicts",
        "pre_cutover_ingest_preview",
    }
    assert all(c["status"] == "ok" for c in by_name.values())
    # Strictly read-only
    assert h["journal_file"].read_bytes() == before_journal
    assert h["baseline_file"].read_bytes() == before_baseline


@pytest.mark.parametrize(
    "fault,expected_check",
    [
        ("unobserved_shortfall", "short_observation_metrics"),
        ("missing_saturday_window", "short_observation_metrics"),
        ("weekend_not_enough_weekdays", "short_observation_metrics"),
        ("ae_lock_on_8951", "alphaengine_owner_lock_8960"),
        ("lock_file_missing", "alphaengine_owner_lock_8960"),
        ("lock_file_free", "alphaengine_owner_lock_8960"),
        ("lock_file_unreadable", "alphaengine_owner_lock_8960"),
        ("bad_env_perm", "two_sided_alphaengine_paths"),
        ("path_mismatch", "two_sided_alphaengine_paths"),
        ("live_tag_mismatch", "web_releases_current_and_live_tag"),
        ("pending_plan_row", "automation_migration_plan"),
        ("cutover_conflict", "cutover_mode_and_env_conflicts"),
        ("launchctl_env_conflict", "cutover_mode_and_env_conflicts"),
        ("plist_env_conflict", "cutover_mode_and_env_conflicts"),
        ("corrupt_plist_read_failure", "cutover_mode_and_env_conflicts"),
        ("pre_cutover_ingest_broken", "pre_cutover_ingest_preview"),
    ],
)
def test_preflight_batch4_blocks_each_violation(tmp_path: Path, fault: str, expected_check: str) -> None:
    h = _build_b4_harness(tmp_path)
    env = dict(h["env"])

    if fault == "unobserved_shortfall":
        # Total wall span is 5 days (432000s), unobserved window is 250000s -> net 182000s < 259200s
        obs = _make_passing_short_obs(unobserved_seconds=250000.0, effective_seconds=260000.0)
        h["short_obs_file"].write_text(json.dumps(obs), encoding="utf-8")
    elif fault == "missing_saturday_window":
        # Mon Nov 23 -> Fri Nov 27 (4 weekdays = 345600s >= 259200s, but NO Saturday window!)
        obs = _make_passing_short_obs(
            t_metrics_live="2026-11-23T00:00:00+00:00",
            last_sample_at="2026-11-27T12:00:00+00:00",
            effective_seconds=340000.0,
            unobserved_seconds=0.0,
        )
        h["short_obs_file"].write_text(json.dumps(obs), encoding="utf-8")
    elif fault == "weekend_not_enough_weekdays":
        # Fri Nov 27 00:00 UTC -> Tue Dec 1 00:00 UTC: total 4 days (345600s) & has Saturday Nov 28,
        # but Mon-Fri Asia/Shanghai observed is only ~48h (Fri+Mon = 172800s < 259200s)!
        obs = _make_passing_short_obs(
            t_metrics_live="2026-11-27T00:00:00+00:00",
            last_sample_at="2026-12-01T00:00:00+00:00",
            effective_seconds=345000.0,
            unobserved_seconds=0.0,
        )
        h["short_obs_file"].write_text(json.dumps(obs), encoding="utf-8")
    elif fault == "ae_lock_on_8951":
        h["set_ae_lock"]("research_host_8951")
    elif fault == "lock_file_missing":
        h["set_ae_lock"]("none")
        # Keep healthz claiming 8960 holds lock while physical lock file is missing!
        st = json.loads(h["state_file"].read_text(encoding="utf-8"))
        st["ae_holder"] = "legacy_bridge_8960"
        h["state_file"].write_text(json.dumps(st), encoding="utf-8")
        h["ae_lock_file"].unlink(missing_ok=True)
    elif fault == "lock_file_free":
        h["set_ae_lock"]("none")
        # Keep healthz claiming 8960 holds lock and file present, but no flock held!
        st = json.loads(h["state_file"].read_text(encoding="utf-8"))
        st["ae_holder"] = "legacy_bridge_8960"
        h["state_file"].write_text(json.dumps(st), encoding="utf-8")
        h["ae_lock_file"].write_text('{"service": "legacy_bridge_8960"}\n', encoding="utf-8")
    elif fault == "lock_file_unreadable":
        h["ae_lock_file"].chmod(0o000)
    elif fault == "bad_env_perm":
        h["rh_env"].chmod(0o644)
    elif fault == "path_mismatch":
        txt = h["rh_env"].read_text(encoding="utf-8").replace(
            "alphaengine_search_cache.sqlite3", "other_cache.sqlite3"
        )
        h["rh_env"].write_text(txt, encoding="utf-8")
        h["rh_env"].chmod(0o600)
    elif fault == "live_tag_mismatch":
        env["FAKE_LIVE_EDGE_BUILD"] = "stale-999"
    elif fault == "pending_plan_row":
        plan = json.loads(h["plan_file"].read_text(encoding="utf-8"))
        plan["rows"][0]["decision"] = "pending"
        h["plan_file"].write_text(json.dumps(plan), encoding="utf-8")
    elif fault == "cutover_conflict":
        txt = h["repo_env"].read_text(encoding="utf-8").replace(
            "DALTON_BRIDGE_MCP_MODE=full", "DALTON_BRIDGE_MCP_MODE=discord_only"
        )
        h["repo_env"].write_text(txt, encoding="utf-8")
    elif fault == "launchctl_env_conflict":
        env["FAKE_LAUNCHCTL_GETENV_KEY"] = "DALTON_BATCH4_CONNECTORS_ENABLED"
        env["FAKE_LAUNCHCTL_GETENV_VAL"] = "true"
    elif fault == "plist_env_conflict":
        _make_plist(
            h["bridge_plist"],
            "com.dalton.researchdata-bridge",
            {
                "DALTON_REPO_ENV_FILE": str(h["repo_env"]),
                "DALTON_BRIDGE_ENV_FILE": str(h["bridge_env"]),
                "DALTON_GUIDEPOINT_OWNERSHIP_FILE": str(h["journal_file"]),
                "DALTON_BRIDGE_MCP_MODE": "forward_migrated",
            },
        )
    elif fault == "corrupt_plist_read_failure":
        h["bridge_plist"].write_text("not-valid-xml-plist", encoding="utf-8")
    elif fault == "pre_cutover_ingest_broken":
        env["FAKE_INGEST_BROKEN"] = "1"

    try:
        r = subprocess.run(
            [
                sys.executable,
                str(PREFLIGHT_PY),
                "--batch4",
                "--repo",
                str(h["repo"]),
                "--home",
                str(h["home"]),
                "--plan-file",
                str(h["plan_file"]),
                "--short-observation-file",
                str(h["short_obs_file"]),
                "--report-json",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    finally:
        if h["ae_lock_file"].exists():
            h["ae_lock_file"].chmod(0o600)
    assert r.returncode == 1
    report = json.loads(r.stdout)
    assert report["ok"] is False
    by_name = {c["check"]: c for c in report["checks"]}
    assert by_name[expected_check]["status"] == "fail", by_name


def test_b4_pre_snapshot_archives_pre_handoff_journal_and_restore_preserves_live_journal(
    tmp_path: Path,
) -> None:
    h = _build_b4_harness(tmp_path)
    snap = _create_b4_pre_snapshot(h)

    manifest = json.loads((snap / "snapshot-manifest.json").read_text(encoding="utf-8"))
    assert manifest["snapshot_stage"] == "b4_pre"
    assert manifest["files"]["plist_bridge"]["existed"] is True
    assert manifest["files"]["plist_research_host"]["existed"] is True
    assert manifest["files"]["plist_proxy"]["existed"] is False
    hj_meta = manifest["files"]["handoff_journal"]
    assert hj_meta["rel_path"] == "files/pre_handoff_journal.json"
    assert hj_meta["archive_only"] is True
    assert (snap / "files" / "pre_handoff_journal.json").is_file()

    # Verify with --stage b4_pre succeeds; wrong stage b5_pre fails
    assert preflight.verify_cutover_snapshot(snap, expected_stage="b4_pre") == []
    assert preflight.verify_cutover_snapshot(snap, expected_stage="b5_pre") != []

    # Mutate live repo .env and live handoff-journal.json (simulating active rollback_b4)
    h["repo_env"].write_text("APP_ENV=dalton\nDALTON_BATCH4_CONNECTORS_ENABLED=true\n", encoding="utf-8")
    live_rollback_journal = {
        "operation": "rollback_b4",
        "operation_id": "rb4-keep-me",
        "completed": False,
        "alphaengine_target_owner": "legacy_bridge_8960",
    }
    h["journal_file"].write_text(json.dumps(live_rollback_journal) + "\n", encoding="utf-8")

    actions = preflight.restore_cutover_snapshot(snap, expected_stage="b4_pre")
    assert any("keep-live handoff_journal" in a for a in actions)
    # repo .env restored back to b3b_steady
    assert "DALTON_BATCH4_CONNECTORS_ENABLED=false" in h["repo_env"].read_text(encoding="utf-8")
    # live handoff-journal.json preserved verbatim!
    assert json.loads(h["journal_file"].read_text(encoding="utf-8")) == live_rollback_journal

    # Tampering with pre_handoff_journal.json breaks SHA-256 verification
    (snap / "files" / "pre_handoff_journal.json").write_text('{"tampered": true}\n', encoding="utf-8")
    tamper_errs = preflight.verify_cutover_snapshot(snap, expected_stage="b4_pre")
    assert any("sha256 mismatch" in e or "size mismatch" in e for e in tamper_errs)

    # Creating b4_pre snapshot when legacy plist_proxy unexpectedly exists is rejected
    _make_plist(h["plist_dir"] / "com.dalton.guidepoint-mcp-proxy.plist", "com.dalton.guidepoint-mcp-proxy", {})
    with pytest.raises(ValueError, match="plist_proxy"):
        preflight.create_cutover_snapshot(
            repo_root=h["repo"],
            home_dir=h["home"],
            snapshot_stage="b4_pre",
            plist_dir=h["plist_dir"],
            repo_env=h["repo_env"],
            bridge_env=h["bridge_env"],
            research_host_env=h["rh_env"],
            guidepoint_env=h["gp_env"],
            tokens_file=h["tokens_file"],
            journal_file=h["journal_file"],
            web_releases_current=h["web_cur"],
        )


# ---------------------------------------------------------------------------
# 2. Single-level rollback guard, dry-run, and 3 interruption breakpoints
# ---------------------------------------------------------------------------


def test_rollback_b4_guard_rejects_stale_or_cross_batch_and_dry_run_is_readonly(tmp_path: Path) -> None:
    h = _build_b4_harness(tmp_path)
    snap_b4 = _create_b4_pre_snapshot(h)

    # 1) Cross-batch: active_batch == b5 -> rejected
    h["baseline_file"].write_text(
        json.dumps({"active_batch": "b5", "rollback_snapshot_dir": str(snap_b4), "pending_transition": None}),
        encoding="utf-8",
    )
    r_b5 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), "--dry-run", str(snap_b4)],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_b5.returncode != 0
    assert "cross-batch" in r_b5.stderr

    # 2) Stale snapshot without b4_pre stage -> rejected
    stale_snap = h["repo"] / "var" / "dalton" / "cutover-snapshots" / "stale-old"
    stale_snap.mkdir(parents=True)
    (stale_snap / "snapshot-manifest.json").write_text(
        json.dumps({"version": 1, "files": {}, "web_releases_current": {}}),
        encoding="utf-8",
    )
    _set_b4_steady_state(h, snap_b4, op_id="sw4-dryrun-001")
    r_stale = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), "--dry-run", str(stale_snap)],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_stale.returncode != 0

    # 3) Valid b4 steady state + matching b4_pre snapshot -> --dry-run succeeds with ZERO mutations
    before_state = h["state_file"].read_bytes()
    before_journal = h["journal_file"].read_bytes()
    before_baseline = h["baseline_file"].read_bytes()
    r_dry = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), "--dry-run", str(snap_b4)],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_dry.returncode == 0, r_dry.stdout + r_dry.stderr
    assert "DRY-RUN complete: zero files modified" in r_dry.stdout
    assert h["state_file"].read_bytes() == before_state
    assert h["journal_file"].read_bytes() == before_journal
    assert h["baseline_file"].read_bytes() == before_baseline


def test_rollback_b4_three_interruption_breakpoints_converge_to_b3b_steady(tmp_path: Path) -> None:
    # Breakpoint #1: Interrupted immediately after pausing admission (pending_transition b3b->b4 registered before first mutation)
    h1 = _build_b4_harness(tmp_path / "bp1")
    snap1 = _create_b4_pre_snapshot(h1)
    h1["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b3b",
                "rollback_snapshot_dir": None,
                "pending_transition": {
                    "op": "switch",
                    "from_batch": "b3b",
                    "to_batch": "b4",
                    "snapshot_dir": str(snap1),
                    "operation_id": "sw4-early",
                },
            }
        ),
        encoding="utf-8",
    )
    h1["journal_file"].write_text(
        json.dumps(
            {
                "operation": "switch_b4",
                "operation_id": "sw4-early",
                "snapshot_dir": str(snap1),
                "phase": "pausing_admission",
                "completed": False,
                "target_owner": "research_host_8951",
                "alphaengine_target_owner": "legacy_bridge_8960",
            }
        ),
        encoding="utf-8",
    )
    adm1 = json.loads(h1["adm_file"].read_text(encoding="utf-8"))
    adm1["paused"] = True
    adm1["pause_host_direct"] = True
    h1["adm_file"].write_text(json.dumps(adm1), encoding="utf-8")

    # Omit snapshot dir -> script resolves it automatically from pending_transition!
    r1 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), "--skip-idle-wait", "--no-db-lock"],
        env=h1["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert "ROLLBACK_B4_OK" in r1.stdout
    # Early switch interruption (only gate closed, b3b->b4 pending): MUST NOT bootout either service
    # and MUST NOT run docker compose up or stop sandboxes!
    st1 = json.loads(h1["state_file"].read_text(encoding="utf-8"))
    assert "bootout:com.dalton.researchdata-bridge" not in st1["events"]
    assert "bootout:com.dalton.research-host" not in st1["events"]
    assert st1["recreate_services"] == []
    assert st1["stopped_sandboxes"] == []
    assert "ai_finance_prepare:8960" in st1["events"]
    assert json.loads(h1["baseline_file"].read_text(encoding="utf-8"))["active_batch"] == "b3b"
    assert json.loads(h1["baseline_file"].read_text(encoding="utf-8"))["pending_transition"] is None
    assert json.loads(h1["adm_file"].read_text(encoding="utf-8"))["paused"] is False
    assert json.loads(h1["journal_file"].read_text(encoding="utf-8"))["completed"] is True

    # Breakpoint #2: Interrupted right after restore_cutover_snapshot() (services down, live rollback_b4 journal preserved)
    h2 = _build_b4_harness(tmp_path / "bp2")
    snap2 = _create_b4_pre_snapshot(h2)
    h2["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b4",
                "rollback_snapshot_dir": str(snap2),
                "pending_transition": {
                    "op": "rollback",
                    "from_batch": "b4",
                    "to_batch": "b3b",
                    "snapshot_dir": str(snap2),
                    "operation_id": "rb4-bp2",
                },
            }
        ),
        encoding="utf-8",
    )
    h2["journal_file"].write_text(
        json.dumps(
            {
                "operation": "rollback_b4",
                "operation_id": "rb4-bp2",
                "snapshot_dir": str(snap2),
                "phase": "restoring_snapshot",
                "completed": False,
                "alphaengine_target_owner": "legacy_bridge_8960",
            }
        ),
        encoding="utf-8",
    )
    h2["set_ae_lock"]("none")
    st2 = json.loads(h2["state_file"].read_text(encoding="utf-8"))
    st2["loaded"] = {}
    st2["ae_holder"] = "none"
    h2["state_file"].write_text(json.dumps(st2), encoding="utf-8")

    r2 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap2), "--skip-idle-wait", "--no-db-lock"],
        env=h2["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert "ROLLBACK_B4_OK" in r2.stdout
    j2 = json.loads(h2["journal_file"].read_text(encoding="utf-8"))
    assert j2["operation"] == "rollback_b4"
    assert j2["operation_id"] == "rb4-bp2"
    assert j2["completed"] is True
    assert json.loads(h2["baseline_file"].read_text(encoding="utf-8"))["active_batch"] == "b3b"
    assert json.loads(h2["adm_file"].read_text(encoding="utf-8"))["paused"] is False

    # Breakpoint #3: Interrupted AFTER baseline-snapshot.json reverted to b3b, BEFORE gate reopened
    h3 = _build_b4_harness(tmp_path / "bp3")
    snap3 = _create_b4_pre_snapshot(h3)
    h3["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b3b",
                "rollback_snapshot_dir": None,
                "pending_transition": None,
            }
        ),
        encoding="utf-8",
    )
    h3["journal_file"].write_text(
        json.dumps(
            {
                "operation": "rollback_b4",
                "operation_id": "rb4-bp3",
                "snapshot_dir": str(snap3),
                "phase": "reopening_gate",
                "completed": False,
                "alphaengine_target_owner": "legacy_bridge_8960",
            }
        ),
        encoding="utf-8",
    )
    adm3 = json.loads(h3["adm_file"].read_text(encoding="utf-8"))
    adm3["paused"] = True
    adm3["pause_host_direct"] = True
    h3["adm_file"].write_text(json.dumps(adm3), encoding="utf-8")

    r3 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap3), "--skip-idle-wait", "--no-db-lock"],
        env=h3["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r3.returncode == 0, r3.stdout + r3.stderr
    assert "ROLLBACK_B4_OK" in r3.stdout
    assert "converging directly to gate reopen" in r3.stdout
    assert json.loads(h3["adm_file"].read_text(encoding="utf-8"))["paused"] is False
    assert json.loads(h3["journal_file"].read_text(encoding="utf-8"))["completed"] is True


# ---------------------------------------------------------------------------
# 3. Live-lock-holder handoff branches (A, B, C), checkpoint busy, TTL<=60s, WAL
# ---------------------------------------------------------------------------


def test_rollback_b4_branch_a_stops_8960_first_refreshes_gp_and_prepares_8951(tmp_path: Path) -> None:
    h = _build_b4_harness(tmp_path)
    snap = _create_b4_pre_snapshot(h)

    # Simulate post-cutover B4 state (:8951 holds AlphaEngine lock, :8960 in forward_migrated,
    # frontend switched to rel-b4, Guidepoint token TTL <= 60s)
    h["repo_env"].write_text(
        h["repo_env"].read_text(encoding="utf-8")
        .replace("DALTON_BATCH4_CONNECTORS_ENABLED=false", "DALTON_BATCH4_CONNECTORS_ENABLED=true")
        .replace("DALTON_BRIDGE_MCP_MODE=full", "DALTON_BRIDGE_MCP_MODE=forward_migrated"),
        encoding="utf-8",
    )
    os.unlink(h["web_cur"])
    os.symlink("rel-b4", h["web_cur"])
    # Make Guidepoint token expiring in 20s (TTL <= 60s)
    h["tokens_file"].write_text(
        json.dumps(
            {
                "access_token": "gp-expiring",
                "refresh_token": "gp-ref-expiring",
                "obtained_at": int(time.time()) - 580,
                "expires_in": 600,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    archive_p = h["cutover_dir"] / "archive-b4.json"
    _write_valid_migration_archive(archive_p, [h["plan_file"]])
    _set_b4_steady_state(
        h,
        snap,
        op_id="sw4-branch-a",
        journal_extra={
            "automation_migration_operation_id": "sw4-branch-a",
            "automation_migration_plan_id": "plan-b4-001",
            "automation_migration_state": "applied",
            "automation_migration_archive": str(archive_p),
            "automation_migration_plan_files": [str(h["plan_file"])],
        },
    )
    h["set_ae_lock"]("research_host_8951")
    st = json.loads(h["state_file"].read_text(encoding="utf-8"))
    st["ae_holder"] = "research_host_8951"
    st["bridge_mcp_mode"] = "forward_migrated"
    h["state_file"].write_text(json.dumps(st), encoding="utf-8")

    r = subprocess.run(
        [
            "/bin/bash",
            str(ROLLBACK_B4_SH),
            str(snap),
            "--archive",
            str(archive_p),
            "--plan-file",
            str(h["plan_file"]),
            "--skip-idle-wait",
            "--no-db-lock",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ROLLBACK_B4_OK" in r.stdout

    final_st = json.loads(h["state_file"].read_text(encoding="utf-8"))
    events = final_st["events"]
    # Verify strict Branch A order: bootout 8960 BEFORE prepare_handoff 8951 BEFORE bootout 8951
    idx_stop_8960 = events.index("bootout:com.dalton.researchdata-bridge")
    idx_gp_refresh = events.index("gp_controlled_refresh:8951")
    idx_prep_8951 = events.index("prepare_handoff:8951")
    idx_stop_8951 = events.index("bootout:com.dalton.research-host")
    assert idx_stop_8960 < idx_gp_refresh < idx_prep_8951 < idx_stop_8951
    assert final_st["gp_refreshed"] is True
    assert final_st["ae_holder"] == "legacy_bridge_8960"
    assert final_st["bridge_mcp_mode"] == "full"
    assert ["backend", "edge"] in final_st["recreate_services"]
    assert "sbx-111" in final_st["stopped_sandboxes"]
    # Verify both direct :8951/ingest/* and forwarded :8960/{wiki,sales-notes}/ingest probes ran
    assert "ingest_8951:wiki" in events
    assert "ingest_8951:sales-notes" in events
    assert "ingest_8960:/wiki/ingest" in events
    assert "ingest_8960:/sales-notes/ingest" in events
    # Verify migrated automations rollback CLI invoked with --archive and --plan-file
    mig_argv = json.loads(h["migrate_log"].read_text(encoding="utf-8"))
    assert mig_argv == ["--rollback", "--archive", str(archive_p), "--plan-file", str(h["plan_file"])]
    # Verify newer refreshed Guidepoint token was preserved after snapshot restore
    live_tok = json.loads(h["tokens_file"].read_text(encoding="utf-8"))
    assert live_tok["access_token"] == "gp-tok-refreshed-controlled"
    # Verify frontend symlink & repo .env restored to b3b_steady
    assert os.readlink(h["web_cur"]) == "rel-b3b"
    assert "DALTON_BATCH4_CONNECTORS_ENABLED=false" in h["repo_env"].read_text(encoding="utf-8")


def test_rollback_b4_branch_a_checkpoint_busy_keeps_8951_online_and_gate_closed(tmp_path: Path) -> None:
    h = _build_b4_harness(tmp_path)
    snap = _create_b4_pre_snapshot(h)
    _set_b4_steady_state(h, snap, op_id="sw4-branch-a-busy")
    h["set_ae_lock"]("research_host_8951")
    st = json.loads(h["state_file"].read_text(encoding="utf-8"))
    st["ae_holder"] = "research_host_8951"
    h["state_file"].write_text(json.dumps(st), encoding="utf-8")

    env = {**h["env"], "FAKE_PREPARE_BUSY_8951": "1"}
    r = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap), "--skip-idle-wait", "--no-db-lock"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r.returncode != 0
    assert "branch-a-prepare-handoff-rh" in r.stderr
    final_st = json.loads(h["state_file"].read_text(encoding="utf-8"))
    # Lock holder :8951 MUST remain loaded/online on checkpoint busy!
    assert "com.dalton.research-host" in final_st["loaded"]
    assert "bootout:com.dalton.research-host" not in final_st["events"]
    # Admission gate remains CLOSED
    assert json.loads(h["adm_file"].read_text(encoding="utf-8"))["paused"] is True


def test_rollback_b4_branch_b_draining_8960_runs_prepare_handoff_before_reload(tmp_path: Path) -> None:
    h = _build_b4_harness(tmp_path)
    snap = _create_b4_pre_snapshot(h)
    h["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b3b",
                "rollback_snapshot_dir": None,
                "pending_transition": {
                    "op": "switch",
                    "from_batch": "b3b",
                    "to_batch": "b4",
                    "snapshot_dir": str(snap),
                    "operation_id": "sw4-branch-b",
                },
            }
        ),
        encoding="utf-8",
    )
    st = json.loads(h["state_file"].read_text(encoding="utf-8"))
    st["ae_holder"] = "legacy_bridge_8960"
    st["bridge_draining"] = True
    h["state_file"].write_text(json.dumps(st), encoding="utf-8")

    r = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap), "--skip-idle-wait", "--no-db-lock"],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    events = json.loads(h["state_file"].read_text(encoding="utf-8"))["events"]
    assert events.index("bootout:com.dalton.research-host") < events.index("prepare_handoff:8960")
    assert events.index("prepare_handoff:8960") < events.index("bootout:com.dalton.researchdata-bridge")


def test_rollback_b4_branch_c_both_stopped_no_receipt_preserves_wal_and_shm(tmp_path: Path) -> None:
    h = _build_b4_harness(tmp_path)
    snap = _create_b4_pre_snapshot(h)
    _set_b4_steady_state(h, snap, op_id="sw4-branch-c-wal")
    h["set_ae_lock"]("none")
    st = json.loads(h["state_file"].read_text(encoding="utf-8"))
    st["loaded"] = {}
    st["ae_holder"] = "none"
    h["state_file"].write_text(json.dumps(st), encoding="utf-8")

    # Place uncheckpointed WAL and SHM files with no handoff receipt
    wal_file = h["ae_cache_db"].with_name(h["ae_cache_db"].name + "-wal")
    shm_file = h["ae_cache_db"].with_name(h["ae_cache_db"].name + "-shm")
    wal_file.write_bytes(b"WAL-UNCHECKPOINTED-DATA")
    shm_file.write_bytes(b"SHM-INDEX-DATA")

    r = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap), "--skip-idle-wait", "--no-db-lock"],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "preserving .sqlite3, .sqlite3-wal, and .sqlite3-shm verbatim" in r.stdout
    assert h["ae_cache_db"].read_bytes() == b"sqlite-test-placeholder"
    assert wal_file.read_bytes() == b"WAL-UNCHECKPOINTED-DATA"
    assert shm_file.read_bytes() == b"SHM-INDEX-DATA"


def test_recovery_bin_publish_includes_batch4_files_and_verifies_sha256(tmp_path: Path) -> None:
    h = _build_b4_harness(tmp_path)
    gp_lock_src = REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "guidepoint_lock.py"
    ae_lock_src = REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "alphaengine_lock.py"

    rec_dir = preflight.publish_recovery_bin_atomic(
        repo_root=h["repo"],
        src_dir=PROD_OPS,
        gp_lock_src=gp_lock_src,
        ae_lock_src=ae_lock_src,
        source_commit="test-b4-sha",
    )
    assert (rec_dir / "rollback_batch4_connectors.sh").is_file()
    assert (rec_dir / "alphaengine_lock.py").is_file()
    assert preflight._verify_recovery_manifest_dir(rec_dir, require_batch4=True) == []

    # Tampering rollback_batch4_connectors.sh breaks verification
    rb_copy = rec_dir.resolve() / "rollback_batch4_connectors.sh"
    rb_copy.write_text("#!/usr/bin/env bash\necho tampered\n", encoding="utf-8")
    errs = preflight._verify_recovery_manifest_dir(rec_dir, require_batch4=True)
    assert any("rollback_batch4_connectors.sh" in e for e in errs)


# ---------------------------------------------------------------------------
# 4. check_bridge.sh staged assertions, realrun scripts, runbook static check, Core exclusion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["full", "forward-migrated", "discord-only"])
def test_check_bridge_sh_staged_assertions_offline(tmp_path: Path, mode: str) -> None:
    """Execute check_bridge.sh embedded verifier offline with create_autospec urllib double.

    - Covers all three modes: `full`, `forward-migrated`, and `discord-only`.
    - Invalid token returns HTTP 401 (matching real researchdata_bridge.py).
    - Ingest preview requests in `forward-migrated` are validated by the REAL
      `OpenWikiStore._ingest_sync` and `MarketDigestPartitionStore._ingest_sales_note_sync`
      on an isolated temp data_root, asserting HTTP 200 preview and zero writes.
    """
    from io import BytesIO
    import urllib.error
    import urllib.request
    from scripts.dalton.research_runtime.host_connectors.library_connectors import MarketDigestPartitionStore
    from src.dalton.research_host.wiki_store import OpenWikiStore

    sh_text = CHECK_BRIDGE_SH.read_text(encoding="utf-8")
    m = re.search(r"<<'PY'\n(.*?)\nPY\s*$", sh_text, re.DOTALL)
    assert m is not None, "Embedded python block not found in check_bridge.sh"
    py_code = m.group(1)

    ingest_root = tmp_path / "real_ingest_root"
    ingest_root.mkdir()
    wiki_store = OpenWikiStore(ingest_root)
    sales_store = MarketDigestPartitionStore(ingest_root)

    env_file = tmp_path / "bridge.env"
    env_file.write_text(
        "DALTON_BRIDGE_TOKEN=test-b-tok\n"
        "DALTON_BRIDGE_ADMIN_TOKEN=test-b-adm\n"
        "DALTON_DISCORD_PROBE_CHANNEL_ID=123456789012345678\n",
        encoding="utf-8",
    )
    host_env_file = tmp_path / "host.env"
    host_env_file.write_text(
        "DALTON_RESEARCH_HOST_TOKEN=test-rh-tok\n"
        "DALTON_RESEARCH_ADMIN_TOKEN=test-rh-adm\n",
        encoding="utf-8",
    )

    class _FakeResp:
        def __init__(self, status: int, body: dict[str, Any]) -> None:
            self.status = status
            self._raw = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

    seen_urls: list[str] = []

    def _fake_urlopen(req: Any, timeout: float = 10.0) -> Any:
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        seen_urls.append(url)
        if url.endswith("/mcp/invalid-token-probe"):
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, BytesIO(b'{"error":"Unauthorized"}'))
        if url == "http://127.0.0.1:8960/healthz":
            mcp_mode = {
                "full": "full",
                "forward-migrated": "forward_migrated",
                "discord-only": "discord_only",
            }[mode]
            return _FakeResp(200, {"ok": True, "server_version": "test", "mcp_mode": mcp_mode})
        if url == "http://127.0.0.1:8951/healthz":
            return _FakeResp(200, {"ok": True, "draining": False})
        if url == "http://127.0.0.1:8951/ingest/wiki":
            payload = json.loads((req.data or b"{}").decode("utf-8"))
            sc, body = wiki_store._ingest_sync(payload)
            if sc >= 400:
                raise urllib.error.HTTPError(url, sc, "Bad Request", {}, BytesIO(json.dumps(body).encode("utf-8")))
            return _FakeResp(sc, body)
        if url == "http://127.0.0.1:8951/ingest/sales-notes":
            payload = json.loads((req.data or b"{}").decode("utf-8"))
            sc, body = sales_store._ingest_sales_note_sync(payload)
            if sc >= 400:
                raise urllib.error.HTTPError(url, sc, "Bad Request", {}, BytesIO(json.dumps(body).encode("utf-8")))
            return _FakeResp(sc, body)
        if url in ("http://127.0.0.1:8960/wiki/ingest", "http://127.0.0.1:8960/sales-notes/ingest"):
            if mode == "discord-only":
                raise urllib.error.HTTPError(
                    url,
                    410,
                    "Gone",
                    {},
                    BytesIO(json.dumps({"ok": False, "error_code": "route_migrated"}).encode("utf-8")),
                )
            payload = json.loads((req.data or b"{}").decode("utf-8"))
            sc, body = (
                wiki_store._ingest_sync(payload)
                if url.endswith("/wiki/ingest")
                else sales_store._ingest_sales_note_sync(payload)
            )
            if sc >= 400:
                raise urllib.error.HTTPError(url, sc, "Bad Request", {}, BytesIO(json.dumps(body).encode("utf-8")))
            return _FakeResp(sc, body)
        if url.startswith("http://127.0.0.1:8951/mcp/"):
            return _FakeResp(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {
                                        "ok": True,
                                        "status": "ok",
                                        "_sources": [{"document_id": "d1", "identity": "expert", "publisher": "GP"}],
                                        "_declared_sources": [{"document_id": "d1", "identity": "broker_report"}],
                                    }
                                ),
                            }
                        ]
                    },
                },
            )
        if url.startswith("http://127.0.0.1:8960/mcp/"):
            body = json.loads((req.data or b"{}").decode("utf-8"))
            if body.get("method") == "tools/list":
                if mode == "discord-only":
                    return _FakeResp(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "result": {
                                "tools": [
                                    {
                                        "name": "research",
                                        "inputSchema": {"properties": {"route": {"enum": ["discord-history"]}}},
                                    }
                                ]
                            },
                        },
                    )
                return _FakeResp(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "tools": [
                                {"name": "catalog"},
                                {"name": "research"},
                                {"name": "finance"},
                                {"name": "macro"},
                                {"name": "news", "inputSchema": {"properties": {"route": {"enum": []}}}},
                                {
                                    "name": "community",
                                    "inputSchema": {
                                        "properties": {
                                            "route": {"enum": ["xueqiu", "employee", "last30days", "x-timeline"]}
                                        }
                                    },
                                },
                            ]
                        },
                    },
                )
            params = body.get("params") or {}
            tname = params.get("name")
            args = params.get("arguments") or {}
            if mode == "discord-only":
                if tname == "research" and args.get("route") == "discord-history":
                    return _FakeResp(
                        200,
                        {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps({"ok": True})}]}},
                    )
                return _FakeResp(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "isError": True,
                            "content": [{"type": "text", "text": json.dumps({"ok": False, "error_code": "bridge_mcp_discord_only"})}],
                        },
                    },
                )
            if mode == "forward-migrated" and tname == "catalog":
                return _FakeResp(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "isError": True,
                            "content": [{"type": "text", "text": json.dumps({"ok": False, "error_code": "route_migrated"})}],
                        },
                    },
                )
            identity = "broker_report"
            if tname == "finance" and args.get("route") == "sec":
                identity = "filing"
            elif tname == "finance" and args.get("route") == "estimates":
                identity = "street_estimate"
            return _FakeResp(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {
                                        "ok": True,
                                        "status": "ok",
                                        "_declared_sources": [
                                            {"document_id": "ae-1", "identity": identity, "publisher": "AE"}
                                        ],
                                        "_sources": [{"document_id": "ae-1", "identity": identity}],
                                    }
                                ),
                            }
                        ]
                    },
                },
            )
        raise AssertionError(f"Unexpected URL: {url}")

    fake_lctl_bin = tmp_path / "fake_launchctl_bin"
    fake_lctl_bin.mkdir(exist_ok=True)
    fake_lctl = fake_lctl_bin / "launchctl"
    fake_lctl.write_text(_FAKE_LAUNCHCTL_BRIDGE_LOADED, encoding="utf-8")
    fake_lctl.chmod(0o755)
    urlopen_double = create_autospec(urllib.request.urlopen, side_effect=_fake_urlopen)
    orig_argv = sys.argv
    orig_urlopen = urllib.request.urlopen
    orig_path = os.environ.get("PATH")
    try:
        os.environ["PATH"] = f"{fake_lctl_bin}:{orig_path or ''}"
        urllib.request.urlopen = urlopen_double
        sys.argv = ["check_bridge.py", str(env_file), str(host_env_file), str(REPO_ROOT), mode]
        exec(compile(py_code, "check_bridge.sh", "exec"), {"__name__": "__main__"})
    finally:
        urllib.request.urlopen = orig_urlopen
        sys.argv = orig_argv
        if orig_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = orig_path

    if mode == "full":
        assert "http://127.0.0.1:8951/mcp/alphaengine" not in seen_urls
        assert "http://127.0.0.1:8951/mcp/company-wiki" in seen_urls
    else:
        assert "http://127.0.0.1:8951/mcp/alphaengine" in seen_urls
        assert "http://127.0.0.1:8960/wiki/ingest" in seen_urls
        assert "http://127.0.0.1:8960/sales-notes/ingest" in seen_urls
    if mode == "forward-migrated":
        assert "http://127.0.0.1:8951/ingest/wiki" in seen_urls
        assert "http://127.0.0.1:8951/ingest/sales-notes" in seen_urls
        # Preview must NOT write any wiki or sales-note markdown files or audit entries
        assert list((ingest_root / "wiki").rglob("*.md")) == []
        assert not (ingest_root / "state" / "sales-notes").exists() or list((ingest_root / "state" / "sales-notes").rglob("*.md")) == []


def test_realrun_static_scan_and_check_env_batch4_compat(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify g4_autonomy.py, g7_bridge.py, and check_env.py pass static scan (zero `from src` in g*.py)
    and all resolve cutover state uniformly through `resolve_connector_cutover_state()`, failing closed on conflicts."""
    import httpx
    from scripts.dalton.realrun import check_env, g4_autonomy, g7_bridge

    scan_res = check_env.scan_realrun_scripts()
    assert scan_res["status"] == "PASS", scan_res

    # 1) b4_forwarding
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "syn-rh-token")
    assert check_env.is_batch4_cutover_active() is True
    assert g7_bridge._is_batch4_enabled() is True

    # 2) b4_discord_only
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "discord_only")
    assert check_env.is_batch4_cutover_active() is True
    assert g7_bridge._is_batch4_enabled() is True

    # 3) b3b_steady
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "false")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "full")
    assert check_env.is_batch4_cutover_active() is False
    assert g7_bridge._is_batch4_enabled() is False

    # 4) Conflicting configurations must FAIL CLOSED in check_bridge, g4_autonomy, and g7_bridge
    for b4_flag, mode_val in (("true", "full"), ("false", "forward_migrated"), ("false", "discord_only")):
        monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", b4_flag)
        monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", mode_val)
        c_res = check_env.check_bridge()
        assert c_res["status"] == "FAIL"
        assert c_res["cutover_state"] == "cutover_mode_conflict"
        with pytest.raises(RuntimeError, match="cutover_mode_conflict"):
            g7_bridge._is_batch4_enabled()
        with pytest.raises(RuntimeError, match="cutover_mode_conflict"):
            g4_autonomy._check_live_internal_literature_today(
                create_autospec(g4_autonomy.RealRunHttpClient),
                meta_watch_id="w1",
                meta_ws_id="ws1",
                googl_watch_id="w2",
                googl_ws_id="ws2",
            )

    # 5) Standalone Core profile is resolved via resolve_profile() + resolve_connector_cutover_state()
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    core_res = check_env.check_bridge()
    assert core_res["status"] == "FAIL"
    assert core_res["cutover_state"] == "core_split_public"
    with pytest.raises(RuntimeError, match="core_split_public"):
        g7_bridge._is_batch4_enabled()

    # 6) Everflow b4_forwarding check_bridge routes to :8951/mcp/company-wiki
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")

    class _FakeHttpxResp:
        def __init__(self, status_code: int, body: dict[str, Any]) -> None:
            self.status_code = status_code
            self._body = body

        def json(self) -> dict[str, Any]:
            return self._body

    class _FakeHttpxClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> _FakeHttpxClient:
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

        def get(self, url: str) -> _FakeHttpxResp:
            if ":8960/healthz" in url:
                return _FakeHttpxResp(200, {"ok": True, "mcp_mode": "forward_migrated"})
            if ":8951/healthz" in url:
                return _FakeHttpxResp(200, {"ok": True, "draining": False})
            raise AssertionError(url)

        def post(self, url: str, **kwargs: Any) -> _FakeHttpxResp:
            assert url == "http://127.0.0.1:8951/mcp/company-wiki"
            assert kwargs["headers"]["Authorization"] == "Bearer syn-rh-token"
            return _FakeHttpxResp(200, {"result": {"content": [{"type": "text", "text": '{"ok": true}'}]}})

    client_cls_double = create_autospec(httpx.Client, side_effect=_FakeHttpxClient)
    monkeypatch.setattr(check_env.httpx, "Client", client_cls_double)

    res = check_env.check_bridge()
    assert res["status"] == "PASS", res
    assert res["cutover_state"] == "b4_forwarding"
    assert res["research_host_url"] == "http://127.0.0.1:8951"


def test_batch4_runbook_commands_paths_and_cli_flags_statically_valid() -> None:
    """Parse every bash command in BATCH4_CONNECTORS_SWITCH_RUNBOOK.md and assert:
    1) Every referenced repository script exists on disk (and recovery-bin scripts are in RECOVERY_BATCH4_REQUIRED_FILES).
    2) Every CLI subcommand and --flag passed to preflight.py, migrate_automation_instructions_b4.py,
       snapshot_research_host.sh, rollback_batch4_connectors.sh, and check_bridge.sh is accepted.
    3) Required chapters (0-4 + Appendix), merged-archive rollback guidance, lock handoff,
       no GNU-only `mv -T`/`mv -Tf`, `--apply --plan-file` + real receipt fields, and Ch4 cross-restart check.
    """
    text = RUNBOOK_B4_MD.read_text(encoding="utf-8")
    for heading in (
        "## 第 0 章",
        "## 第一章",
        "## 第二章",
        "## 第三章",
        "## 第四章",
        "## 附录",
        "传入全部参与合并的计划文件",
        "rh_require_ops_lock_held",
        "rh_release_ops_lock",
        "manual_switch_frontend_release",
        "--apply",
        "--plan-file",
        "--init-if-missing",
        "--allow-down",
        "verify-switch-ready",
        "record-b4-forwarding-baseline",
        "check-forwarding-exit",
        "dalton_data_task_defs",
        "trigger_source = 'cron'",
        "updated_count",
        "verified_rows",
        "short_observation_metrics.json",
        "automation_executions",
        "dalton_data_task_runs",
    ):
        assert heading in text, f"Missing required runbook section/guidance: {heading}"

    # Explicitly forbid GNU-only `mv -T` / `mv -Tf` (unsupported on macOS) and stale receipt fields
    assert not re.search(r"\bmv\s+-[A-Za-z]*T", text), "Runbook must not use GNU-only `mv -T` on macOS"
    assert "applied_rows" not in text
    assert "readback_verified" not in text

    # Extract all fenced bash blocks
    blocks = re.findall(r"```bash\n(.*?)```", text, re.DOTALL)
    assert len(blocks) >= 15

    # Join line continuations and split compound commands on && / ; / || / newlines
    raw_cmds: list[str] = []
    for blk in blocks:
        joined = re.sub(r"\\\n[ \t]*", " ", blk)
        for line in joined.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            for part in re.split(r"\s*(?:&&|\|\|)\s*", line):
                p = part.strip()
                if p:
                    raw_cmds.append(p)

    # Collect accepted flags from shell script --help outputs
    def _shell_flags(script_path: Path) -> set[str]:
        r = subprocess.run(
            ["/bin/bash", str(script_path), "--help"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert r.returncode == 0, f"{script_path} --help failed: {r.stderr}"
        return set(re.findall(r"--[a-z][a-z0-9-]*", r.stdout))

    shell_flag_map = {
        "snapshot_research_host.sh": _shell_flags(SNAPSHOT_SH),
        "rollback_batch4_connectors.sh": _shell_flags(ROLLBACK_B4_SH),
        "check_bridge.sh": {"--mode", "--help"},
        "wait_backend_idle.sh": {"--max-wait-seconds"},
        "backup.sh": _shell_flags(SNAPSHOT_SH.parent / "backup.sh"),
    }

    mig_mod = _load_module("dalton_migrate_b4_static_check", MIGRATE_B4_PY)
    preflight_sub_parser = preflight._build_subcommand_parser()
    preflight_main_parser = preflight._build_preflight_parser()

    checked_invocations = 0

    for cmd in raw_cmds:
        # Unwrap simple variable assignments like SNAP_B4_DIR="$(bash ...)"
        m_sub = re.match(r'^[A-Z0-9_]+="\$\((.*)\)"$', cmd)
        if m_sub:
            cmd = m_sub.group(1).strip()

        # Check every repository script path mentioned in the command exists
        for rel_script in re.findall(r"scripts/dalton/[A-Za-z0-9_./-]+\.(?:py|sh)", cmd):
            assert (REPO_ROOT / rel_script).is_file(), f"Runbook references missing script: {rel_script}"
        for rec_script in re.findall(r"var/dalton/cutover-snapshots/recovery-bin/([A-Za-z0-9_.-]+)", cmd):
            assert rec_script in preflight.RECOVERY_BATCH4_REQUIRED_FILES, (
                f"Runbook recovery-bin script not in RECOVERY_BATCH4_REQUIRED_FILES: {rec_script}"
            )

        # Strip leading VAR=VAL env prefixes for shlex tokenization
        try:
            tokens = shlex.split(cmd)
        except ValueError:
            continue
        while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
            tokens.pop(0)
        if not tokens:
            continue

        # Validate preflight.py calls using real argparse parsers
        if len(tokens) >= 2 and tokens[1].endswith("scripts/dalton/ops/prod/preflight.py"):
            cli_args = [t.replace("$(pwd)", str(REPO_ROOT)).replace("${HOME}", "/tmp") for t in tokens[2:]]
            if cli_args and cli_args[0] in preflight._SUBCOMMANDS:
                preflight_sub_parser.parse_args(cli_args)
            else:
                preflight_main_parser.parse_args(cli_args)
            checked_invocations += 1
            continue

        # Validate migrate_automation_instructions_b4.py calls using its real CLI parser
        if len(tokens) >= 2 and tokens[1].endswith("scripts/dalton/ops/prod/migrate_automation_instructions_b4.py"):
            cli_args = tokens[2:]
            mig_mod._parse_cli_args(cli_args)
            checked_invocations += 1
            continue

        # Validate shell script invocations and all --flags
        if tokens[0] == "bash" and len(tokens) >= 2:
            script_name = Path(tokens[1]).name
            if script_name in shell_flag_map:
                allowed_flags = shell_flag_map[script_name]
                for tok in tokens[2:]:
                    if tok.startswith("--"):
                        flag_name = tok.split("=", 1)[0]
                        assert flag_name in allowed_flags, (
                            f"Runbook passes unsupported flag {flag_name!r} to {script_name} (allowed={sorted(allowed_flags)})"
                        )
                checked_invocations += 1

    assert checked_invocations >= 20, f"Expected >=20 validated CLI invocations in runbook, got {checked_invocations}"


def test_batch4_step3_files_excluded_from_standalone_core_package() -> None:
    """Ensure all Step 3 Everflow prod ops files are excluded by Standalone Core release gate."""
    core_mod = _load_module("dalton_check_core_b4_s3", CHECK_CORE_PY)
    assert "scripts/dalton/ops" in core_mod.EXPORT_FORBIDDEN_PATHS
    # Public source directories must remain zero-hit for proprietary terms
    report = core_mod.check_core_release_package(repo_root=REPO_ROOT)
    assert report.public_source_hits == [], f"Unexpected proprietary hits in public sources: {report.public_source_hits}"


def test_deploy_main_shares_ops_lock_and_guards_both_initial_and_reexec(tmp_path: Path) -> None:
    """Verify deploy_main.sh shares .ops.lock with manual cutover/rollback, succeeds in steady state,
    refuses concurrent cutover/rollback, enforces guard in BOTH initial and DALTON_DEPLOY_REEXECED resume paths,
    and allows manual_switch_frontend_release to reuse inherited FD 8."""
    h = _build_b4_harness(tmp_path)
    deploy_lock = tmp_path / "deploy.lock"
    ops_lock = h["cutover_dir"] / ".ops.lock"
    base_env = {
        **h["env"],
        "DALTON_DEPLOY_LOCK_FILE": str(deploy_lock),
        "DALTON_OPS_LOCK_FILE": str(ops_lock),
    }

    # 1) Steady b3b_steady: _acquire_deploy_lock + _check_connectors_cutover_guard succeeds AND holds .ops.lock
    r_steady = subprocess.run(
        [
            "/bin/bash",
            "-c",
            textwrap.dedent(
                f"""\
                set -euo pipefail
                DALTON_DEPLOY_LIB_ONLY=1 source "{DEPLOY_MAIN_SH}"
                _acquire_deploy_lock
                _check_connectors_cutover_guard
                # While deploy holds .ops.lock, a concurrent rh_acquire_ops_lock in a child must FAIL!
                if bash -c 'source "{HANDOFF_LIB_SH}" && rh_acquire_ops_lock concurrent_cutover' 2>/dev/null; then
                  echo "ERROR: concurrent rh_acquire_ops_lock unexpectedly succeeded" >&2
                  exit 1
                fi
                release_deploy_lock
                # After release_deploy_lock, manual cutover can acquire .ops.lock cleanly
                bash -c 'source "{HANDOFF_LIB_SH}" && rh_acquire_ops_lock post_deploy && rh_release_ops_lock'
                echo "STEADY_DEPLOY_LOCK_OK"
                """
            ),
        ],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_steady.returncode == 0, r_steady.stdout + r_steady.stderr
    assert "STEADY_DEPLOY_LOCK_OK" in r_steady.stdout

    # 2) While manual cutover holds .ops.lock, deploy_main.sh _acquire_deploy_lock is BLOCKED
    r_blocked_lock = subprocess.run(
        [
            "/bin/bash",
            "-c",
            textwrap.dedent(
                f"""\
                set -euo pipefail
                source "{HANDOFF_LIB_SH}"
                rh_acquire_ops_lock "manual_switch_b4"
                set +e
                # Clear inherited env marker so child simulates a separate routine deploy terminal
                env -u DALTON_OPS_LOCK_HELD_FD -u DALTON_OPS_LOCK_OWNER_PID bash -c '
                  DALTON_DEPLOY_LIB_ONLY=1 source "{DEPLOY_MAIN_SH}"
                  _acquire_deploy_lock
                ' 8>&-
                rc=$?
                set -e
                rh_release_ops_lock
                exit "${{rc}}"
                """
            ),
        ],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_blocked_lock.returncode != 0
    assert "shared ops lock" in r_blocked_lock.stderr

    # 3) pending_transition blocks BOTH initial guard AND DALTON_DEPLOY_REEXECED resume path
    snap = _create_b4_pre_snapshot(h)
    h["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b3b",
                "rollback_snapshot_dir": None,
                "pending_transition": {
                    "op": "switch",
                    "from_batch": "b3b",
                    "to_batch": "b4",
                    "snapshot_dir": str(snap),
                    "operation_id": "sw4-lock-hold-test",
                },
            }
        ),
        encoding="utf-8",
    )
    r_init_guard = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f'set -euo pipefail; DALTON_DEPLOY_LIB_ONLY=1 source "{DEPLOY_MAIN_SH}"; _check_connectors_cutover_guard',
        ],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_init_guard.returncode != 0
    assert "pending_transition" in r_init_guard.stderr

    # Simulate DALTON_DEPLOY_REEXECED resume branch hitting _check_connectors_cutover_guard
    state_f = tmp_path / "reexec.state"
    state_f.write_text(
        "DEPLOY_RESUME_PROTOCOL=1\nDEPLOY_FF_DONE=1\nPRE_FF=aaaa\nTARGET=bbbb\n",
        encoding="utf-8",
    )
    reexec_helper = textwrap.dedent(
        """\
        import fcntl, os, subprocess, sys
        d_lock, o_lock, script = sys.argv[1:4]
        dfd = os.open(d_lock, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(dfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(dfd, 0)
        os.write(dfd, f"pid={os.getpid()}\\n".encode())
        os.dup2(dfd, 9)
        os.set_inheritable(9, True)
        ofd = os.open(o_lock, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(ofd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.dup2(ofd, 8)
        os.set_inheritable(8, True)
        env = dict(os.environ)
        env["DALTON_DEPLOY_LOCK_HELD_FD"] = "9"
        env["DALTON_DEPLOY_LOCK_OWNER_PID"] = str(os.getpid())
        env["DALTON_OPS_LOCK_HELD_FD"] = "8"
        env["DALTON_OPS_LOCK_OWNER_PID"] = str(os.getpid())
        r = subprocess.run(["/bin/bash", script], env=env, pass_fds=(8, 9))
        sys.exit(r.returncode)
        """
    )
    r_reexec = subprocess.run(
        [sys.executable, "-c", reexec_helper, str(deploy_lock), str(ops_lock), str(DEPLOY_MAIN_SH)],
        env={
            **base_env,
            "DALTON_DEPLOY_REEXECED": "bbbb",
            "DALTON_DEPLOY_STATE_FILE": str(state_f),
        },
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_reexec.returncode != 0
    assert "pending_transition" in r_reexec.stderr

    # 4) manual_switch_frontend_release reuses inherited FD 8 inside manual cutover shell and swaps symlink atomically
    (h["repo"] / "web" / "releases" / "rel-b3b" / "assets" / "index-old.js").write_text("old\n", encoding="utf-8")
    (h["repo"] / "web" / "releases" / "rel-b4" / "assets" / "index-new.js").write_text("new\n", encoding="utf-8")
    r_fe = subprocess.run(
        [
            "/bin/bash",
            "-c",
            textwrap.dedent(
                f"""\
                set -euo pipefail
                source "{HANDOFF_LIB_SH}"
                rh_acquire_ops_lock "manual_switch_b4"
                DALTON_REPO_ROOT="{h['repo']}" DALTON_DEPLOY_LIB_ONLY=1 bash -c \
                  'source "{DEPLOY_MAIN_SH}" && manual_switch_frontend_release "$1"' _ "rel-b4"
                rh_require_ops_lock_held
                rh_release_ops_lock
                """
            ),
        ],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_fe.returncode == 0, r_fe.stdout + r_fe.stderr
    assert os.readlink(h["web_cur"]) == "rel-b4"


# ---------------------------------------------------------------------------
# 5. Round-2 targeted tests for Lead decisions & Codex/Grok review items
# ---------------------------------------------------------------------------


def test_ingest_preview_payloads_pass_real_wiki_and_sales_notes_handlers_without_writing(tmp_path: Path) -> None:
    """Lead #1 / Codex C2 / Grok G1: Verify canonical preview payloads pass REAL `_ingest_sync`
    and `_ingest_sales_note_sync` with HTTP 200 and zero persisted files, while bare `{"dry_run": true}` fails 400."""
    from scripts.dalton.research_runtime.host_connectors.library_connectors import MarketDigestPartitionStore
    from src.dalton.research_host.wiki_store import OpenWikiStore

    wiki_store = OpenWikiStore(tmp_path)
    sales_store = MarketDigestPartitionStore(tmp_path)

    # Confirm bare {"dry_run": true} fails with real HTTP 400 on both handlers
    bad_w_code, bad_w_body = wiki_store._ingest_sync({"dry_run": True})
    assert bad_w_code == 400 and bad_w_body.get("error_code") == "invalid_target_type"
    bad_s_code, bad_s_body = sales_store._ingest_sales_note_sync({"dry_run": True})
    assert bad_s_code == 400 and bad_s_body.get("error_code") == "missing_institution"

    # Confirm canonical preview payloads return HTTP 200 preview and write ZERO documents/audit files
    w_code, w_body = wiki_store._ingest_sync(preflight.build_wiki_ingest_preview_payload(nonce="test-w-1"))
    assert w_code == 200, w_body
    assert w_body.get("ok") is True and w_body.get("status") == "preview"

    s_code, s_body = sales_store._ingest_sales_note_sync(
        preflight.build_sales_notes_ingest_preview_payload(nonce="test-s-1")
    )
    assert s_code == 200, s_body
    assert s_body.get("ok") is True and s_body.get("status") == "preview" and s_body.get("dry_run") is True

    assert list((tmp_path / "wiki").rglob("*.md")) == []
    assert not (tmp_path / "state" / "sales-notes").exists() or list((tmp_path / "state" / "sales-notes").rglob("*.md")) == []
    assert not wiki_store.audit_file.exists()
    assert not sales_store.audit_path.exists()


def test_forward_cutover_runbook_step1_to_step6_from_normal_b3b_steady(tmp_path: Path) -> None:
    """Lead #2 / Codex C1: Starting from normal `b3b_steady` (open gate, completed journal),
    running Step 1 -> Step 2 (without target_owner) -> Step 3 (close gate) -> Step 4/6 (set target_owner)
    succeeds cleanly in order while preserving existing target_owner at Step 2."""
    h = _build_b4_harness(tmp_path)
    script = textwrap.dedent(
        f"""\
        set -euo pipefail
        source "{HANDOFF_LIB_SH}"
        rh_acquire_ops_lock "manual_switch_b4"
        rh_require_ops_lock_held
        SNAP_B4_DIR="$(bash "{SNAPSHOT_SH}" --stage b4_pre --label b4-cutover --print-path)"
        bash "{SNAPSHOT_SH}" --verify "${{SNAP_B4_DIR}}" --stage b4_pre >/dev/null
        # Step 2: baseline pending_transition + journal-set WITHOUT target_owner (gate still open!)
        "{sys.executable}" "{PREFLIGHT_PY}" baseline-set \
          --repo "{h['repo']}" --lock-fd 8 \
          --pending-transition-json "{{\\"op\\":\\"switch\\",\\"from_batch\\":\\"b3b\\",\\"to_batch\\":\\"b4\\",\\"snapshot_dir\\":\\"${{SNAP_B4_DIR}}\\"}}" >/dev/null
        "{sys.executable}" "{PREFLIGHT_PY}" journal-set \
          --repo "{h['repo']}" --lock-fd 8 \
          operation=switch_b4 operation_id=sw4-seq-1 snapshot_dir="${{SNAP_B4_DIR}}" \
          phase=pausing_admission completed=false >/dev/null
        # Step 3: pause admission gate
        "{sys.executable}" "{PREFLIGHT_PY}" gate-set \
          --repo "{h['repo']}" --paused true --pause-host-direct true --no-db-lock \
          --operation switch_b4 --reason "test_step_order" >/dev/null
        # Step 4: after gate closed, target_owner and alphaengine_target_owner writes succeed
        "{sys.executable}" "{PREFLIGHT_PY}" journal-set \
          --repo "{h['repo']}" --lock-fd 8 \
          phase=preparing_alphaengine_handoff target_owner=research_host_8951 alphaengine_target_owner=legacy_bridge_8960 >/dev/null
        # Step 6: flip alphaengine_target_owner to research_host_8951
        "{sys.executable}" "{PREFLIGHT_PY}" journal-set \
          --repo "{h['repo']}" --lock-fd 8 \
          phase=switching_alphaengine_owner target_owner=research_host_8951 alphaengine_target_owner=research_host_8951 >/dev/null
        rh_release_ops_lock
        echo "FORWARD_SEQ_OK"
        """
    )
    r = subprocess.run(["/bin/bash", "-c", script], env=h["env"], capture_output=True, text=True, timeout=25, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "FORWARD_SEQ_OK" in r.stdout
    j = json.loads(h["journal_file"].read_text(encoding="utf-8"))
    assert j["operation"] == "switch_b4"
    assert j["completed"] is False
    assert j["target_owner"] == "research_host_8951"
    assert j["alphaengine_target_owner"] == "research_host_8951"


def test_alphaengine_lock_holder_held_lock_with_healthz_timeout_blocks_branch_c(tmp_path: Path) -> None:
    """Lead #4 / Codex C4: When a real temporary `.alphaengine.owner.lock` flock is held by `:8951`
    but `:8951/healthz` times out/fails, `alphaengine-lock-holder` MUST fail (never return Branch C)
    and `rollback_batch4_connectors.sh` MUST preserve gate-closed and leave services untouched."""
    h = _build_b4_harness(tmp_path)
    snap = _create_b4_pre_snapshot(h)
    _set_b4_steady_state(h, snap, op_id="sw4-timeout-8951")
    h["set_ae_lock"]("research_host_8951")
    env = {**h["env"], "FAKE_HEALTHZ_TIMEOUT_8951": "1"}

    # 1) Direct alphaengine-lock-holder call returns exit 1 and branch=ERROR
    r_alh = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "alphaengine-lock-holder",
            "--repo",
            str(h["repo"]),
            "--home",
            str(h["home"]),
            "--bridge-env",
            str(h["bridge_env"]),
            "--research-host-env",
            str(h["rh_env"]),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_alh.returncode == 1
    out_alh = json.loads(r_alh.stdout)
    assert out_alh["ok"] is False
    assert out_alh["branch"] == "ERROR"
    assert out_alh["lock_file_locked"] is True

    # 2) rollback_batch4_connectors.sh stops safely without entering Branch C or booting out either service
    r_rb = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap), "--skip-idle-wait", "--no-db-lock"],
        env=env,
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    assert r_rb.returncode != 0
    assert "detect-alphaengine-lock-holder" in r_rb.stderr
    st = json.loads(h["state_file"].read_text(encoding="utf-8"))
    assert "bootout:com.dalton.research-host" not in st["events"]
    assert "bootout:com.dalton.researchdata-bridge" not in st["events"]
    assert json.loads(h["adm_file"].read_text(encoding="utf-8"))["paused"] is True

    # 3) Held lock with corrupt metadata also fails closed
    h["set_ae_lock"]("__CORRUPT__")
    r_corrupt = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "alphaengine-lock-holder",
            "--repo",
            str(h["repo"]),
            "--home",
            str(h["home"]),
            "--bridge-env",
            str(h["bridge_env"]),
            "--research-host-env",
            str(h["rh_env"]),
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_corrupt.returncode == 1
    assert json.loads(r_corrupt.stdout)["branch"] == "ERROR"


@pytest.mark.parametrize("receipt_mode", ["missing", "corrupt", "op_id_mismatch"])
def test_prepare_alphaengine_handoff_requires_valid_persisted_receipt_on_disk(
    tmp_path: Path,
    receipt_mode: str,
) -> None:
    """Lead #5 / Codex C5: Even when HTTP returns 200 handoff_ready=true, missing/corrupt/mismatched
    persisted receipt on disk MUST fail `prepare-alphaengine-handoff` and keep lock holder online."""
    h = _build_b4_harness(tmp_path)
    snap = _create_b4_pre_snapshot(h)
    _set_b4_steady_state(h, snap, op_id=f"sw4-rcpt-{receipt_mode}")
    h["set_ae_lock"]("research_host_8951")
    env = {**h["env"], "FAKE_RECEIPT_MODE": receipt_mode}

    r_rb = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap), "--skip-idle-wait", "--no-db-lock"],
        env=env,
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    assert r_rb.returncode != 0
    assert "branch-a-prepare-handoff-rh" in r_rb.stderr
    st = json.loads(h["state_file"].read_text(encoding="utf-8"))
    assert "com.dalton.research-host" in st["loaded"]
    assert "bootout:com.dalton.research-host" not in st["events"]
    assert json.loads(h["adm_file"].read_text(encoding="utf-8"))["paused"] is True


def test_held_parent_ops_lock_blocks_rollback_until_released(tmp_path: Path) -> None:
    """Lead #7 / Codex C6 / Grok G4: When the forward-cutover parent Bash shell holds `.ops.lock`
    on FD 8, child `rollback_batch4_connectors.sh` fails until parent calls `rh_release_ops_lock`."""
    h = _build_b4_harness(tmp_path)
    snap = _create_b4_pre_snapshot(h)
    h["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b3b",
                "rollback_snapshot_dir": None,
                "pending_transition": {
                    "op": "switch",
                    "from_batch": "b3b",
                    "to_batch": "b4",
                    "snapshot_dir": str(snap),
                    "operation_id": "sw4-lock-hold-test",
                },
            }
        ),
        encoding="utf-8",
    )

    script = textwrap.dedent(
        f"""\
        set -euo pipefail
        source "{HANDOFF_LIB_SH}"
        rh_acquire_ops_lock "manual_switch_b4"
        rh_require_ops_lock_held

        # While parent holds .ops.lock, rollback child MUST fail with lock busy
        set +e
        bash "{ROLLBACK_B4_SH}" "{snap}" --skip-idle-wait --no-db-lock >/tmp/rb_locked_out.$$ 2>&1
        rc_locked=$?
        set -e
        if [[ "${{rc_locked}}" -eq 0 ]]; then
          echo "ERROR: rollback unexpectedly succeeded while parent held .ops.lock" >&2
          exit 1
        fi
        rm -f /tmp/rb_locked_out.$$

        # Follow runbook handoff: release .ops.lock, then execute rollback -> MUST succeed!
        rh_release_ops_lock
        bash "{ROLLBACK_B4_SH}" "{snap}" --skip-idle-wait --no-db-lock
        """
    )
    r = subprocess.run(["/bin/bash", "-c", script], env=h["env"], capture_output=True, text=True, timeout=30, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ROLLBACK_B4_OK" in r.stdout


def test_legacy_rollback_research_host_blocked_after_b4_and_ignores_b4_pre_snapshots(tmp_path: Path) -> None:
    """Codex C7: Legacy `rollback_research_host.sh` refuses to run (without closing admission gate)
    once Batch 4 has started, and `snapshot-latest --allowed-stage none --allowed-stage b3b_pre` skips b4_pre."""
    h = _build_b4_harness(tmp_path)
    snap_b4 = _create_b4_pre_snapshot(h)
    h["baseline_file"].write_text(
        json.dumps({"active_batch": "b4", "rollback_snapshot_dir": str(snap_b4), "pending_transition": None}),
        encoding="utf-8",
    )

    # 1) Legacy rollback_research_host.sh refuses live invocation BEFORE touching admission gate
    r_leg = subprocess.run(
        ["/bin/bash", str(ROLLBACK_LEGACY_SH), "--skip-idle-wait", "--no-db-lock"],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_leg.returncode != 0
    assert "rollback_batch4_connectors.sh" in r_leg.stderr or "single-level rollback guard" in r_leg.stderr
    # Admission gate MUST still be open (never paused!)
    assert json.loads(h["adm_file"].read_text(encoding="utf-8"))["paused"] is False

    # 2) snapshot-latest with legacy allowed stages rejects/skips the b4_pre snapshot
    r_lat = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "snapshot-latest",
            "--repo",
            str(h["repo"]),
            "--allowed-stage",
            "none",
            "--allowed-stage",
            "b3b_pre",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_lat.returncode == 1
    assert "no valid cutover snapshots" in r_lat.stderr


def test_rollback_b4_auto_reads_recorded_migration_archive_and_blocks_if_missing(tmp_path: Path) -> None:
    """Codex C8: Rollback/rerun automatically loads recorded migration archive & plan files from
    `handoff-journal.json` even without CLI flags, and refuses to reopen gate if archive is missing."""
    # Case A: archive recorded in journal -> auto-rolled back without passing --archive/--plan-file on CLI
    h1 = _build_b4_harness(tmp_path / "case_a")
    snap1 = _create_b4_pre_snapshot(h1)
    h1["set_ae_lock"]("research_host_8951")
    mig_mod = _load_module("dalton_migrate_b4_case_a", MIGRATE_B4_PY)
    p2_orig = "Use tools.researchdata.research(route='office') for docs."
    p2_tgt = "Use tools.dalton_office.search_office() for docs."
    p2_payload: dict[str, Any] = {
        "schema_version": 1,
        "plan_id": "plan-b4-001",
        "rows": [
            {
                "automation_id": "auto-3",
                "user_id": "user-b4-1",
                "workspace_id": "ws-b4-1",
                "name": "auto-office",
                "decision": "apply",
                "original_instruction": p2_orig,
                "original_additional_context": None,
                "original_instruction_sha256": mig_mod.instruction_sha256(p2_orig),
                "original_additional_context_sha256": mig_mod.additional_context_sha256(None),
                "target_instruction": p2_tgt,
                "target_additional_context": None,
                "target_instruction_sha256": mig_mod.instruction_sha256(p2_tgt),
                "target_additional_context_sha256": mig_mod.additional_context_sha256(None),
            }
        ],
    }
    p2_payload["plan_sha256"] = mig_mod.compute_plan_sha256(p2_payload)
    p2 = h1["cutover_dir"] / "plan2.json"
    p2.write_text(json.dumps(p2_payload, indent=2) + "\n", encoding="utf-8")
    arch1 = h1["cutover_dir"] / "automation-instructions-b4-archive-plan-b4-001.json"
    _write_valid_migration_archive(arch1, [h1["plan_file"], p2])
    _set_b4_steady_state(
        h1,
        snap1,
        op_id="sw4-auto-arch-a",
        journal_extra={
            "automation_migration_operation_id": "sw4-auto-arch-a",
            "automation_migration_plan_id": "plan-b4-001",
            "automation_migration_state": "applied",
            "automation_migration_archive": str(arch1),
            "automation_migration_plan_files": [str(h1["plan_file"]), str(p2)],
        },
    )
    r1 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap1), "--skip-idle-wait", "--no-db-lock"],
        env=h1["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert json.loads(h1["migrate_log"].read_text(encoding="utf-8")) == [
        "--rollback",
        "--archive",
        str(arch1),
        "--plan-file",
        str(h1["plan_file"]),
        "--plan-file",
        str(p2),
    ]
    j1_done = json.loads(h1["journal_file"].read_text(encoding="utf-8"))
    assert j1_done["completed"] is True
    assert j1_done["automation_migration_state"] is None
    assert j1_done["automation_migration_operation_id"] is None

    # Case B: migration recorded as applied (or pending where --verify-unapplied fails),
    # and archive missing -> MUST reject BEFORE mutating journal, pointer, or gate!
    h2 = _build_b4_harness(tmp_path / "case_b")
    snap2 = _create_b4_pre_snapshot(h2)
    h2["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b3b",
                "rollback_snapshot_dir": None,
                "pending_transition": {
                    "op": "switch",
                    "from_batch": "b3b",
                    "to_batch": "b4",
                    "snapshot_dir": str(snap2),
                    "operation_id": "sw4-auto-arch-b",
                },
            }
        ),
        encoding="utf-8",
    )
    h2["set_ae_lock"]("research_host_8951")
    h2["journal_file"].write_text(
        json.dumps(
            {
                "operation": "switch_b4",
                "operation_id": "sw4-auto-arch-b",
                "completed": False,
                "snapshot_dir": str(snap2),
                "target_owner": "research_host_8951",
                "alphaengine_target_owner": "research_host_8951",
                "automation_migration_operation_id": "sw4-auto-arch-b",
                "automation_migration_plan_id": "plan-b4-001",
                "automation_migration_state": "pending",
                "automation_migration_archive": str(h2["cutover_dir"] / "nonexistent-archive.json"),
                "automation_migration_plan_files": [str(h2["plan_file"])],
            }
        ),
        encoding="utf-8",
    )
    r2 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap2), "--skip-idle-wait", "--no-db-lock"],
        env={**h2["env"], "FAKE_MIGRATE_VERIFY_UNAPPLIED_FAIL": "1"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r2.returncode != 0
    assert "rollback-automations-archive-missing" in r2.stderr
    assert "REJECTED BEFORE STATE CHANGE" in r2.stderr
    assert json.loads(h2["adm_file"].read_text(encoding="utf-8"))["paused"] is False
    # Pre-mutation rejection left services, journal, pointer, and gate untouched!
    st2 = json.loads(h2["state_file"].read_text(encoding="utf-8"))
    assert "bootout:com.dalton.research-host" not in st2["events"]
    assert "bootout:com.dalton.researchdata-bridge" not in st2["events"]


def test_b4_pre_snapshot_requires_existing_valid_pre_handoff_journal(tmp_path: Path) -> None:
    """Codex C11: `b4_pre` snapshot creation refuses missing/corrupt handoff-journal.json,
    and verification rejects `existed=false` or non-JSON `files/pre_handoff_journal.json`."""
    h = _build_b4_harness(tmp_path)
    snap = _create_b4_pre_snapshot(h)

    # 1) Manifest marking handoff_journal existed=false MUST fail verification
    m_path = snap / "snapshot-manifest.json"
    m = json.loads(m_path.read_text(encoding="utf-8"))
    (snap / "files" / "pre_handoff_journal.json").unlink()
    m["files"]["handoff_journal"]["existed"] = False
    m["files"]["handoff_journal"]["sha256"] = None
    m["files"]["handoff_journal"]["size"] = 0
    m_path.write_text(json.dumps(m), encoding="utf-8")
    errs = preflight.verify_cutover_snapshot(snap, expected_stage="b4_pre")
    assert any("existed=true" in e or "existed=false" in e for e in errs), errs

    # 2) Creating b4_pre when live handoff-journal.json is missing MUST raise FileNotFoundError
    h["journal_file"].unlink()
    with pytest.raises(FileNotFoundError, match="handoff_journal"):
        preflight.create_cutover_snapshot(
            repo_root=h["repo"],
            home_dir=h["home"],
            snapshot_stage="b4_pre",
            plist_dir=h["plist_dir"],
            repo_env=h["repo_env"],
            bridge_env=h["bridge_env"],
            research_host_env=h["rh_env"],
            guidepoint_env=h["gp_env"],
            tokens_file=h["tokens_file"],
            journal_file=h["journal_file"],
            web_releases_current=h["web_cur"],
        )


def test_rollback_b4_never_writes_token_inside_snapshot_dir_and_ai_finance_blocks_reopen(tmp_path: Path) -> None:
    """Grok G5 & Codex C13: When live INTERNAL_SERVICE_TOKEN differs from snapshot and Step 6 fails
    (e.g. AI Finance `prepare` returns 503), SNAP_B4_DIR remains completely unmodified (zero new files),
    temp token file is cleaned up, and admission gate stays closed."""
    h = _build_b4_harness(tmp_path)
    snap = _create_b4_pre_snapshot(h)
    before_snap_files = sorted(str(p.relative_to(snap)) for p in snap.rglob("*"))

    # Mutate live INTERNAL_SERVICE_TOKEN so preserve_pre_restore_backend_token triggers
    h["repo_env"].write_text(
        h["repo_env"].read_text(encoding="utf-8").replace("syn-internal-svc-005", "syn-rotated-svc-999"),
        encoding="utf-8",
    )
    _set_b4_steady_state(h, snap, op_id="sw4-tok-ai-fin")
    h["set_ae_lock"]("research_host_8951")

    iso_tmp = tmp_path / "iso_tmp"
    iso_tmp.mkdir()
    env = {**h["env"], "TMPDIR": str(iso_tmp), "FAKE_AI_FINANCE_BROKEN": "1"}
    r = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap), "--skip-idle-wait", "--no-db-lock"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r.returncode != 0
    assert "6/7 live-probes" in r.stderr
    assert json.loads(h["adm_file"].read_text(encoding="utf-8"))["paused"] is True
    # SNAP_B4_DIR MUST remain untouched (read-only)!
    after_snap_files = sorted(str(p.relative_to(snap)) for p in snap.rglob("*"))
    assert after_snap_files == before_snap_files
    # Temp token file cleaned up even on failure!
    assert list(iso_tmp.glob("dalton_b4_pre_restore_token.*")) == []


def test_rollback_b4_gate_open_journal_write_failure_reports_gate_already_open(tmp_path: Path) -> None:
    """Grok G7: If gate reopen & verify succeed and only final `completed=true` journal write fails,
    script clearly reports that admission gate IS ALREADY OPEN (not closed)."""
    src = ROLLBACK_B4_SH.read_text(encoding="utf-8")
    assert "fail_gate_open_journal_pending" in src
    # Directly verify fail_gate_open_journal_pending output message when invoked
    r = subprocess.run(
        [
            "/bin/bash",
            "-c",
            textwrap.dedent(
                """\
                set -euo pipefail
                ROLLBACK_RERUN_SCRIPT="scripts/dalton/ops/prod/rollback_batch4_connectors.sh"
                SNAPSHOT_DIR="/tmp/snap"
                ARCHIVE_FILE=""
                PLAN_FILES=()
                BACKEND_URL="http://127.0.0.1:8000"
                RH_PYTHON_BIN="/usr/bin/python3"
                RH_PREFLIGHT_PY="preflight.py"
                RH_REPO_ROOT="/repo"
                eval "$(sed -n '/^format_rerun_cmd()/,/^}/p' """
                + f'"{ROLLBACK_B4_SH}"'
                + """)"
                eval "$(sed -n '/^fail_gate_open_journal_pending()/,/^}/p' """
                + f'"{ROLLBACK_B4_SH}"'
                + """)"
                fail_gate_open_journal_pending "7/7 mark-completed" "disk full"
                """
            ),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert r.returncode == 1
    assert "ADMISSION GATE IS ALREADY OPEN AND VERIFIED" in r.stderr
    assert "MAINTENANCE ADMISSION GATE REMAINS CLOSED" not in r.stderr
    assert "journal-set" in r.stderr
    assert "GATE STATE: OPEN" in r.stderr


# ---------------------------------------------------------------------------
# 6. Round-3 hardening tests (Lead #1-#5, Codex C2-1..C2-11, Grok G2-1..G2-6)
# ---------------------------------------------------------------------------


def test_single_level_rollback_guard_strict_combination_operation_id_and_legacy_retirement(
    tmp_path: Path,
) -> None:
    """Lead #2, Codex C2-1, Grok G2-3:
    1) Stale b3b->b4 pending_transition cannot bypass active_batch=b5.
    2) active_batch=b4 with NO registered snapshot anywhere rejects even an explicit valid b4_pre snapshot.
    3) Conflicting registered snapshot paths between baseline and journal are rejected.
    4) Mismatched --operation-id or pending/journal operation_id is rejected BEFORE any state mutation.
    5) After B4 completes and rolls back to b3b, legacy rollback_research_host.sh remains permanently retired.
    """
    h = _build_b4_harness(tmp_path)
    snap_b4 = _create_b4_pre_snapshot(h)
    snap_b4_other = _create_b4_pre_snapshot(h)

    # 1) active_batch=b5 + stale b3b->b4 pending_transition -> REJECTED
    h["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b5",
                "rollback_snapshot_dir": None,
                "pending_transition": {
                    "op": "switch",
                    "from_batch": "b3b",
                    "to_batch": "b4",
                    "snapshot_dir": str(snap_b4),
                },
            }
        ),
        encoding="utf-8",
    )
    ok, _info, errs = preflight.verify_rollback_target(
        repo_root=h["repo"],
        script_name="rollback_batch4_connectors.sh",
        snapshot_dir=snap_b4,
        expected_stage="b4_pre",
    )
    assert not ok and any("cross-batch" in e for e in errs), errs

    # 2) active_batch=b4 with NO registered snapshot in baseline, pending, or journal -> REJECTED
    h["baseline_file"].write_text(
        json.dumps({"active_batch": "b4", "rollback_snapshot_dir": None, "pending_transition": None}),
        encoding="utf-8",
    )
    h["journal_file"].write_text(
        json.dumps({"operation": "switch_b4", "operation_id": "sw4-no-snap", "completed": True}),
        encoding="utf-8",
    )
    ok2, _info2, errs2 = preflight.verify_rollback_target(
        repo_root=h["repo"],
        script_name="rollback_batch4_connectors.sh",
        snapshot_dir=snap_b4,
        expected_stage="b4_pre",
    )
    assert not ok2 and any("no registered snapshot_dir" in e for e in errs2), errs2

    # 3) Conflicting snapshot paths between baseline.rollback_snapshot_dir and journal.snapshot_dir -> REJECTED
    h["baseline_file"].write_text(
        json.dumps({"active_batch": "b4", "rollback_snapshot_dir": str(snap_b4), "pending_transition": None}),
        encoding="utf-8",
    )
    h["journal_file"].write_text(
        json.dumps(
            {
                "operation": "switch_b4",
                "operation_id": "sw4-conflict",
                "snapshot_dir": str(snap_b4_other),
                "completed": True,
            }
        ),
        encoding="utf-8",
    )
    ok3, _info3, errs3 = preflight.verify_rollback_target(
        repo_root=h["repo"],
        script_name="rollback_batch4_connectors.sh",
        snapshot_dir=snap_b4,
        expected_stage="b4_pre",
    )
    assert not ok3 and any("conflicting registered snapshot paths" in e for e in errs3), errs3

    # 4) Mismatched --operation-id rejected by rollback_batch4_connectors.sh BEFORE any state change
    h["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b3b",
                "rollback_snapshot_dir": None,
                "pending_transition": {
                    "op": "switch",
                    "from_batch": "b3b",
                    "to_batch": "b4",
                    "snapshot_dir": str(snap_b4),
                    "operation_id": "sw4-real-op",
                },
            }
        ),
        encoding="utf-8",
    )
    h["journal_file"].write_text(
        json.dumps(
            {
                "operation": "switch_b4",
                "operation_id": "sw4-real-op",
                "snapshot_dir": str(snap_b4),
                "completed": False,
            }
        ),
        encoding="utf-8",
    )
    before_adm = h["adm_file"].read_bytes()
    before_journal = h["journal_file"].read_bytes()
    before_baseline = h["baseline_file"].read_bytes()
    r_bad_op = subprocess.run(
        [
            "/bin/bash",
            str(ROLLBACK_B4_SH),
            str(snap_b4),
            "--operation-id",
            "sw4-wrong-op",
            "--skip-idle-wait",
            "--no-db-lock",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_bad_op.returncode != 0
    assert "operation_id mismatch" in r_bad_op.stderr
    assert h["adm_file"].read_bytes() == before_adm
    assert h["journal_file"].read_bytes() == before_journal
    assert h["baseline_file"].read_bytes() == before_baseline

    # 5) Once B4 started and rolled back to b3b (completed=True), legacy rollback_research_host.sh stays retired!
    r_bs = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "baseline-set",
            "--repo",
            str(h["repo"]),
            "--active-batch",
            "b4",
            "--rollback-snapshot-dir",
            str(snap_b4),
            "--pending-transition-json",
            "null",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert r_bs.returncode == 0, r_bs.stderr
    assert json.loads(h["baseline_file"].read_text(encoding="utf-8"))["legacy_8943_rollback_retired"] is True

    # Simulate rollback back to b3b steady with completed=True
    r_bs_back = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "baseline-set",
            "--repo",
            str(h["repo"]),
            "--active-batch",
            "b3b",
            "--rollback-snapshot-dir",
            "null",
            "--pending-transition-json",
            "null",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert r_bs_back.returncode == 0, r_bs_back.stderr
    assert json.loads(h["baseline_file"].read_text(encoding="utf-8"))["legacy_8943_rollback_retired"] is True
    h["journal_file"].write_text(
        json.dumps({"operation": "rollback_b4", "operation_id": "rb4-done", "completed": True}),
        encoding="utf-8",
    )
    ok_leg, _info_leg, errs_leg = preflight.verify_rollback_target(
        repo_root=h["repo"],
        script_name="rollback_research_host.sh",
    )
    assert not ok_leg and any("permanently retired" in e for e in errs_leg), errs_leg


def test_baseline_set_init_if_missing_and_verify_switch_ready_protect_existing_state(tmp_path: Path) -> None:
    """Codex C2-2: Prep `--init-if-missing` never wipes existing active/pending pointer,
    `verify-switch-ready` enforces steady b3b + null pending + completed journal under FD 8,
    and `baseline-set` refuses clobbering an existing pending_transition with a new switch."""
    h = _build_b4_harness(tmp_path)
    h["baseline_file"].unlink(missing_ok=True)

    # 1) --init-if-missing creates baseline when absent
    r1 = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "baseline-set",
            "--repo",
            str(h["repo"]),
            "--init-if-missing",
            "--active-batch",
            "b3b",
            "--rollback-snapshot-dir",
            "null",
            "--pending-transition-json",
            "null",
            "--print-json",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert r1.returncode == 0, r1.stderr
    assert json.loads(r1.stdout)["active_batch"] == "b3b"

    # 2) verify-switch-ready passes on steady b3b + completed journal
    r_ready = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "verify-switch-ready",
            "--repo",
            str(h["repo"]),
            "--from-batch",
            "b3b",
            "--to-batch",
            "b4",
            "--json",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert r_ready.returncode == 0, r_ready.stdout + r_ready.stderr
    assert json.loads(r_ready.stdout)["ok"] is True

    # 3) Once b4 is live or pending_transition exists, --init-if-missing MUST refuse without modifying file
    b4_state = {
        "active_batch": "b4",
        "rollback_snapshot_dir": "/tmp/snap-live",
        "pending_transition": None,
        "legacy_8943_rollback_retired": True,
    }
    h["baseline_file"].write_text(json.dumps(b4_state), encoding="utf-8")
    r_clobber = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "baseline-set",
            "--repo",
            str(h["repo"]),
            "--init-if-missing",
            "--active-batch",
            "b3b",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert r_clobber.returncode != 0
    assert json.loads(h["baseline_file"].read_text(encoding="utf-8")) == b4_state

    # 4) verify-switch-ready blocks when active_batch=b4 or pending_transition != null or journal incomplete
    r_not_ready = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "verify-switch-ready",
            "--repo",
            str(h["repo"]),
            "--from-batch",
            "b3b",
            "--to-batch",
            "b4",
            "--json",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert r_not_ready.returncode == 1
    assert json.loads(r_not_ready.stdout)["ok"] is False

    # 5) baseline-set refuses overwriting an existing pending_transition with a new op=switch transition
    existing_pt = {"op": "switch", "from_batch": "b3b", "to_batch": "b4", "snapshot_dir": "/tmp/snap-a"}
    h["baseline_file"].write_text(
        json.dumps({"active_batch": "b3b", "rollback_snapshot_dir": None, "pending_transition": existing_pt}),
        encoding="utf-8",
    )
    r_overwrite = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "baseline-set",
            "--repo",
            str(h["repo"]),
            "--pending-transition-json",
            json.dumps({"op": "switch", "from_batch": "b3b", "to_batch": "b4", "snapshot_dir": "/tmp/snap-b"}),
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert r_overwrite.returncode != 0
    assert json.loads(h["baseline_file"].read_text(encoding="utf-8"))["pending_transition"] == existing_pt


def test_early_rollback_persists_pending_transition_before_gate_close_even_with_migration(tmp_path: Path) -> None:
    """Codex C2-3: Starting rollback from early switch pending (b3b->b4) persists rollback pending_transition
    with origin_transition='b3b->b4' BEFORE closing the gate, even when migration requires rollback."""
    h = _build_b4_harness(tmp_path)
    snap = _create_b4_pre_snapshot(h)
    h["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b3b",
                "rollback_snapshot_dir": None,
                "pending_transition": {
                    "op": "switch",
                    "from_batch": "b3b",
                    "to_batch": "b4",
                    "snapshot_dir": str(snap),
                    "operation_id": "sw4-early-mig",
                },
            }
        ),
        encoding="utf-8",
    )
    h["journal_file"].write_text(
        json.dumps(
            {
                "operation": "switch_b4",
                "operation_id": "sw4-early-mig",
                "snapshot_dir": str(snap),
                "completed": False,
                "automation_migration_state": "applied",
                "automation_migration_archive": str(h["cutover_dir"] / "missing-arch.json"),
                "automation_migration_plan_files": [str(h["plan_file"])],
            }
        ),
        encoding="utf-8",
    )
    r = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap), "--skip-idle-wait", "--no-db-lock"],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    assert r.returncode != 0
    assert "rollback-automations-archive-missing" in r.stderr
    assert "REJECTED BEFORE STATE CHANGE" in r.stderr
    # Round 5 pre-mutation rejection guarantee: missing archive rejects BEFORE touching pointer/journal/gate
    bs_untouched = json.loads(h["baseline_file"].read_text(encoding="utf-8"))
    assert bs_untouched["pending_transition"]["op"] == "switch"
    assert json.loads(h["adm_file"].read_text(encoding="utf-8"))["paused"] is False

    # Now provide a valid archive + force gate-set failure -> rollback MUST persist pending_transition
    # with origin_transition='b3b->b4' BEFORE attempting gate close.
    valid_arch = h["cutover_dir"] / "valid-early-arch.json"
    _write_valid_migration_archive(valid_arch, [h["plan_file"]])
    j_valid = json.loads(h["journal_file"].read_text(encoding="utf-8"))
    j_valid["automation_migration_operation_id"] = "sw4-early-mig"
    j_valid["automation_migration_plan_id"] = "plan-b4-001"
    j_valid["automation_migration_archive"] = str(valid_arch)
    h["journal_file"].write_text(json.dumps(j_valid), encoding="utf-8")
    r_gate_fail = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap), "--skip-idle-wait", "--no-db-lock"],
        env={**h["env"], "FAKE_BACKEND_REJECT_GATE_VERIFY": "1"},
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    assert r_gate_fail.returncode != 0
    bs = json.loads(h["baseline_file"].read_text(encoding="utf-8"))
    pt = bs["pending_transition"]
    assert isinstance(pt, dict)
    assert pt["op"] == "rollback"
    assert pt["from_batch"] == "b4"
    assert pt["to_batch"] == "b3b"
    assert pt["origin_transition"] == "b3b->b4"
    assert pt["operation_id"]


def test_rollback_b4_branch_c_live_8951_runs_guidepoint_ttl_refresh_and_drain(tmp_path: Path) -> None:
    """Codex C2-4: When :8960 was stopped (AlphaEngine lock free -> Branch C) while :8951 is still alive
    with Guidepoint token TTL <= 60s, Branch C runs drain-refresher on live :8951 before bootout."""
    h = _build_b4_harness(tmp_path)
    snap = _create_b4_pre_snapshot(h)
    h["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b3b",
                "rollback_snapshot_dir": None,
                "pending_transition": {
                    "op": "switch",
                    "from_batch": "b3b",
                    "to_batch": "b4",
                    "snapshot_dir": str(snap),
                    "operation_id": "sw4-step5-stopped-8960",
                },
            }
        ),
        encoding="utf-8",
    )
    h["journal_file"].write_text(
        json.dumps(
            {
                "operation": "switch_b4",
                "operation_id": "sw4-step5-stopped-8960",
                "snapshot_dir": str(snap),
                "completed": False,
                "alphaengine_target_owner": "legacy_bridge_8960",
            }
        ),
        encoding="utf-8",
    )
    # Simulate Step 5 stopped :8960 (AE lock FREE!), :8951 STILL ALIVE with Guidepoint TTL=20s
    h["set_ae_lock"]("none")
    st = json.loads(h["state_file"].read_text(encoding="utf-8"))
    st["loaded"] = {"com.dalton.research-host": True}
    st["ae_holder"] = "none"
    h["state_file"].write_text(json.dumps(st), encoding="utf-8")
    h["tokens_file"].write_text(
        json.dumps(
            {
                "access_token": "gp-tok-expiring-branch-c",
                "refresh_token": "gp-ref-expiring-branch-c",
                "obtained_at": int(time.time()) - 580,
                "expires_in": 600,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    r = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap), "--skip-idle-wait", "--no-db-lock"],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ROLLBACK_B4_OK" in r.stdout
    st_after = json.loads(h["state_file"].read_text(encoding="utf-8"))
    events = st_after["events"]
    assert "gp_controlled_refresh:8951" in events, events
    assert "drain:8951" in events, events
    assert events.index("gp_controlled_refresh:8951") < events.index("bootout:com.dalton.research-host")
    assert events.index("drain:8951") < events.index("bootout:com.dalton.research-host")
    tok_after = json.loads(h["tokens_file"].read_text(encoding="utf-8"))
    assert tok_after["access_token"] == "gp-tok-refreshed-controlled"


def test_rollback_b4_breakpoint2_recovers_rotated_backend_token_from_container_on_401(tmp_path: Path) -> None:
    """Codex C2-5: On Breakpoint #2 rerun after .env was restored to old token and temp token file was cleaned up,
    the live container still holds a rotated INTERNAL_SERVICE_TOKEN and returns HTTP 401 for the old token.
    Pre-recreate gate-verify recovers via in-memory container env, recreates backend, and converges cleanly."""
    h = _build_b4_harness(tmp_path)
    snap = _create_b4_pre_snapshot(h)
    before_snap_files = sorted(str(p.relative_to(snap)) for p in snap.rglob("*"))

    # Both live .env and snapshot .env have the old token ('syn-internal-svc-005'),
    # while running backend container still holds a rotated token ('syn-rotated-live-777').
    st = json.loads(h["state_file"].read_text(encoding="utf-8"))
    st["backend_service_token"] = "syn-rotated-live-777"
    st["loaded"] = {}
    st["ae_holder"] = "none"
    h["state_file"].write_text(json.dumps(st), encoding="utf-8")
    h["set_ae_lock"]("none")

    h["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b4",
                "rollback_snapshot_dir": str(snap),
                "pending_transition": {
                    "op": "rollback",
                    "from_batch": "b4",
                    "to_batch": "b3b",
                    "snapshot_dir": str(snap),
                    "operation_id": "rb4-rotated-tok",
                },
            }
        ),
        encoding="utf-8",
    )
    h["journal_file"].write_text(
        json.dumps(
            {
                "operation": "rollback_b4",
                "operation_id": "rb4-rotated-tok",
                "snapshot_dir": str(snap),
                "phase": "restoring_snapshot",
                "completed": False,
            }
        ),
        encoding="utf-8",
    )

    r = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap), "--skip-idle-wait", "--no-db-lock"],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ROLLBACK_B4_OK" in r.stdout
    st_after = json.loads(h["state_file"].read_text(encoding="utf-8"))
    # Confirmed it actually hit 401 first, recovered via container env, then recreated backend to old token!
    assert "backend_401" in st_after["events"]
    assert st_after["backend_service_token"] == "syn-internal-svc-005"
    # Rotated token never leaked into stdout/stderr or snapshot dir!
    assert "syn-rotated-live-777" not in r.stdout
    assert "syn-rotated-live-777" not in r.stderr
    assert sorted(str(p.relative_to(snap)) for p in snap.rglob("*")) == before_snap_files


def test_rollback_b4_migration_state_rolled_back_skips_repeat_and_pending_verifies_unapplied(
    tmp_path: Path,
) -> None:
    """Lead #5, Codex C2-6, Grok G2-1:
    1) Breakpoint #3 with automation_migration_archive still recorded AND automation_migration_state='rolled_back'
       converges directly to gate reopen WITHOUT teardown or re-running --rollback.
    2) automation_migration_state='pending' with no archive runs read-only --verify-unapplied before stopping services.
    3) Unit test of real `verify_plan_unapplied()` verifies SET TRANSACTION READ ONLY and catches applied rows.
    """
    # Part 1: Breakpoint #3 with recorded archive AND state=rolled_back -> skips repeat rollback & teardown
    h1 = _build_b4_harness(tmp_path / "bp3_rolled_back")
    snap1 = _create_b4_pre_snapshot(h1)
    arch1 = h1["cutover_dir"] / "automation-instructions-b4-archive-plan-b4-001.json"
    _write_valid_migration_archive(arch1, [h1["plan_file"]])
    h1["baseline_file"].write_text(
        json.dumps({"active_batch": "b3b", "rollback_snapshot_dir": None, "pending_transition": None}),
        encoding="utf-8",
    )
    h1["journal_file"].write_text(
        json.dumps(
            {
                "operation": "rollback_b4",
                "operation_id": "rb4-bp3-mig-done",
                "snapshot_dir": str(snap1),
                "phase": "reopening_gate",
                "completed": False,
                "automation_migration_state": "rolled_back",
                "automation_migration_archive": str(arch1),
                "automation_migration_plan_files": [str(h1["plan_file"])],
            }
        ),
        encoding="utf-8",
    )
    adm1 = json.loads(h1["adm_file"].read_text(encoding="utf-8"))
    adm1["paused"] = True
    adm1["pause_host_direct"] = True
    h1["adm_file"].write_text(json.dumps(adm1), encoding="utf-8")

    r1 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap1), "--skip-idle-wait", "--no-db-lock"],
        env=h1["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert "converging directly to gate reopen" in r1.stdout
    assert not h1["migrate_log"].exists(), "must not re-invoke --rollback when state is already rolled_back"
    st1 = json.loads(h1["state_file"].read_text(encoding="utf-8"))
    assert "bootout:com.dalton.research-host" not in st1["events"]
    assert "bootout:com.dalton.researchdata-bridge" not in st1["events"]

    # Part 2: state=pending with missing archive -> runs --verify-unapplied; when DB untouched, marks rolled_back & converges
    h2 = _build_b4_harness(tmp_path / "pending_unapplied")
    snap2 = _create_b4_pre_snapshot(h2)
    h2["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b3b",
                "rollback_snapshot_dir": None,
                "pending_transition": {
                    "op": "switch",
                    "from_batch": "b3b",
                    "to_batch": "b4",
                    "snapshot_dir": str(snap2),
                    "operation_id": "sw4-pend-unapplied",
                },
            }
        ),
        encoding="utf-8",
    )
    h2["journal_file"].write_text(
        json.dumps(
            {
                "operation": "switch_b4",
                "operation_id": "sw4-pend-unapplied",
                "snapshot_dir": str(snap2),
                "completed": False,
                "automation_migration_state": "pending",
                "automation_migration_archive": str(h2["cutover_dir"] / "never-created-arch.json"),
                "automation_migration_plan_files": [str(h2["plan_file"])],
            }
        ),
        encoding="utf-8",
    )
    r2 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap2), "--skip-idle-wait", "--no-db-lock"],
        env=h2["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert json.loads(h2["migrate_log"].read_text(encoding="utf-8")) == [
        "--verify-unapplied",
        "--plan-file",
        str(h2["plan_file"]),
    ]
    j2 = json.loads(h2["journal_file"].read_text(encoding="utf-8"))
    assert j2["completed"] is True
    assert j2["automation_migration_state"] is None
    assert j2["automation_migration_operation_id"] is None
    assert j2["completed"] is True

    # Part 3: Direct unit test of real migrate_automation_instructions_b4.verify_plan_unapplied()
    import asyncio

    mig_mod = _load_module("dalton_migrate_b4_verify_unapplied_test", MIGRATE_B4_PY)
    orig_inst = "Call tools.researchdata.research(route='alphaengine')"
    tgt_inst = "Call tools.dalton_alphaengine.search_library()"
    plan_payload = {
        "schema_version": 1,
        "plan_id": "plan-verify-001",
        "rows": [
            {
                "automation_id": "auto-1",
                "user_id": "user-1",
                "workspace_id": "ws-1",
                "name": "test-auto",
                "decision": "apply",
                "original_instruction": orig_inst,
                "original_additional_context": None,
                "original_instruction_sha256": mig_mod.instruction_sha256(orig_inst),
                "original_additional_context_sha256": mig_mod.additional_context_sha256(None),
                "target_instruction": tgt_inst,
                "target_additional_context": None,
                "target_instruction_sha256": mig_mod.instruction_sha256(tgt_inst),
                "target_additional_context_sha256": mig_mod.additional_context_sha256(None),
            }
        ],
    }
    plan_payload["plan_sha256"] = mig_mod.compute_plan_sha256(plan_payload)

    class _FakeCursor:
        def __init__(self, row_to_return: dict[str, Any] | None) -> None:
            self.row = row_to_return
            self.sqls: list[str] = []

        async def __aenter__(self) -> "_FakeCursor":
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            self.sqls.append(sql)

        async def fetchone(self) -> dict[str, Any] | None:
            return self.row

    class _FakeTx:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_a: object) -> None:
            return None

    class _FakeConn:
        def __init__(self, row_to_return: dict[str, Any] | None) -> None:
            self.cur = _FakeCursor(row_to_return)

        def transaction(self) -> _FakeTx:
            return _FakeTx()

        def cursor(self, **_kw: Any) -> _FakeCursor:
            return self.cur

    untouched_conn = _FakeConn(
        {
            "automation_id": "auto-1",
            "user_id": "user-1",
            "instruction": orig_inst,
            "additional_context": None,
            "audit_history": [],
        }
    )
    res_ok = asyncio.run(mig_mod.verify_plan_unapplied([plan_payload], conn=untouched_conn))
    assert res_ok["ok"] is True and res_ok["unapplied"] is True
    assert any("SET TRANSACTION READ ONLY" in s for s in untouched_conn.cur.sqls)

    applied_conn = _FakeConn(
        {
            "automation_id": "auto-1",
            "user_id": "user-1",
            "instruction": tgt_inst,
            "additional_context": None,
            "audit_history": [{"action": mig_mod.APPLY_ACTION, "migration_plan_id": "plan-verify-001"}],
        }
    )
    res_bad = asyncio.run(mig_mod.verify_plan_unapplied([plan_payload], conn=applied_conn))
    assert res_bad["ok"] is False and res_bad["unapplied"] is False
    assert res_bad["applied_or_modified_rows"][0]["reason"] == "apply_audit_entry_present"


def test_rollback_b4_every_failure_exit_logs_gate_state_and_next_cmd_and_safe_reopen(tmp_path: Path) -> None:
    """Lead #1 & Grok G2-4:
    1) Closed-gate failure writes gate_state='closed', last_error_step, next_action to handoff-journal.json & stderr.
    2) Unknown-gate failure writes gate_state='unknown', last_error_step, next_action to handoff-journal.json & stderr.
    3) --keep-admission-paused writes phase='completed_gate_paused', gate_state='closed', next_action & prints next cmd.
    4) If wait_backend_idle fails while b3b_steady is 100% verified intact, script safely reopens the gate.
    """
    # 1) Closed-gate failure (Step 6 probe failure)
    h1 = _build_b4_harness(tmp_path / "fail_closed")
    snap1 = _create_b4_pre_snapshot(h1)
    _set_b4_steady_state(h1, snap1, op_id="sw4-fail-closed")
    h1["set_ae_lock"]("research_host_8951")
    r1 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap1), "--skip-idle-wait", "--no-db-lock"],
        env={**h1["env"], "FAKE_AI_FINANCE_BROKEN": "1"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r1.returncode != 0
    assert "GATE STATE: CLOSED" in r1.stderr
    assert "Next command" in r1.stderr
    j1 = json.loads(h1["journal_file"].read_text(encoding="utf-8"))
    assert j1["gate_state"] == "closed"
    assert j1["last_error_step"] == "6/7 live-probes"
    assert "rollback_batch4_connectors.sh" in j1["next_action"]
    assert j1["completed"] is False

    # 2) Unknown-gate failure (1/7 verify-gate rejected by backend)
    h2 = _build_b4_harness(tmp_path / "fail_unknown")
    snap2 = _create_b4_pre_snapshot(h2)
    _set_b4_steady_state(h2, snap2, op_id="sw4-fail-unknown")
    h2["set_ae_lock"]("research_host_8951")
    r2 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap2), "--skip-idle-wait", "--no-db-lock"],
        env={**h2["env"], "FAKE_BACKEND_REJECT_GATE_VERIFY": "1"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r2.returncode != 0
    assert "GATE STATE: UNKNOWN" in r2.stderr
    assert "Next command" in r2.stderr
    j2 = json.loads(h2["journal_file"].read_text(encoding="utf-8"))
    assert j2["gate_state"] == "unknown"
    assert j2["last_error_step"] == "1/7 verify-gate"
    assert "gate-set" in j2["next_action"]

    # 3) --keep-admission-paused records explicit completed_gate_paused state and prints reopen+finalize cmd
    h3 = _build_b4_harness(tmp_path / "keep_paused")
    snap3 = _create_b4_pre_snapshot(h3)
    _set_b4_steady_state(h3, snap3, op_id="sw4-keep-paused")
    h3["set_ae_lock"]("research_host_8951")
    r3 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap3), "--keep-admission-paused", "--skip-idle-wait", "--no-db-lock"],
        env=h3["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r3.returncode == 0, r3.stdout + r3.stderr
    assert "GATE STATE: CLOSED" in r3.stdout
    assert "completed=true" in r3.stdout
    j3 = json.loads(h3["journal_file"].read_text(encoding="utf-8"))
    assert j3["phase"] == "completed_gate_paused"
    assert j3["gate_state"] == "closed"
    assert j3["completed"] is False
    assert "gate-set" in j3["next_action"]

    # 4) Safe auto-reopen when wait_backend_idle fails while b3b_steady is already 100% verified intact
    h4 = _build_b4_harness(tmp_path / "safe_reopen_idle_fail")
    snap4 = _create_b4_pre_snapshot(h4)
    # Put baseline in active_batch=b4 (so it doesn't hit early_switch_pending fast path before wait_backend_idle),
    # while live services/config/locks are actually healthy b3b_steady and wait_backend_idle fails!
    _set_b4_steady_state(h4, snap4, op_id="sw4-safe-reopen-idle")
    # Create a failing wait_backend_idle.sh copy in a temp scripts dir by pointing WAIT_BACKEND_IDLE timeout to fail
    fake_fail_docker = h4["repo"] / "bin_fail_idle" / "docker"
    fake_fail_docker.parent.mkdir(parents=True)
    orig_docker = Path(h4["env"]["DOCKER_BIN"]).read_text(encoding="utf-8")
    # Make `docker exec ... psql` inside wait_backend_idle return active threads=1 so wait_backend_idle times out
    patched_docker = orig_docker.replace(
        'if args and args[0] == "exec":',
        'if args and args[0] == "exec":\n    if "psql" in args:\n        print("1|0|0|0")\n        sys.exit(0)',
    )
    _write_exec(fake_fail_docker, patched_docker)
    env4 = {**h4["env"], "DOCKER_BIN": str(fake_fail_docker), "DALTON_ROLLBACK_IDLE_WAIT_S": "1"}
    r4 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap4), "--no-db-lock"],
        env=env4,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r4.returncode == 0, r4.stdout + r4.stderr
    assert "ROLLBACK_B4_OK" in r4.stdout
    assert "safely converging to reopen gate" in r4.stdout
    assert json.loads(h4["adm_file"].read_text(encoding="utf-8"))["paused"] is False
    assert json.loads(h4["journal_file"].read_text(encoding="utf-8"))["completed"] is True


def test_ai_finance_prepare_probe_exercises_real_config_and_transport_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex C2-7: Real `handle_ai_finance_prepare_probe` loads DALTON_AI_FINANCE_CONFIG, invokes
    real `_ai_finance_transport` (`:8951` in B4, local `:8960` in b3b_steady) with zero disk writes,
    catches corrupt config (503 config_invalid), and `probe-services` enforces expected transport_target."""
    import asyncio
    from types import SimpleNamespace
    from scripts.dalton import researchdata_bridge as rb

    state_root = tmp_path / "ai_fin_state"
    state_root.mkdir()
    cfg_file = tmp_path / "ai_fin_config.json"
    cfg_file.write_text(json.dumps({"state_root": str(state_root)}), encoding="utf-8")

    owner_uuid = "11111111-1111-4111-8111-111111111111"
    monkeypatch.setenv("DALTON_AI_FINANCE_OWNER_USER_ID", owner_uuid)

    ready_envelope = {
        "jsonrpc": "2.0",
        "id": "probe-1",
        "result": {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "ok": True,
                            "data": {
                                "isError": False,
                                "structuredContent": {"authenticated": True, "status": "ready"},
                            },
                        }
                    ),
                }
            ]
        },
    }

    # 1) B4 forwarding -> real _ai_finance_transport calls :8951/mcp/alphaengine with controlled probe header
    http_calls: list[dict[str, Any]] = []

    class _FakeResp:
        def json(self) -> dict[str, Any]:
            return ready_envelope

    class _FakeSharedHttp:
        async def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float) -> _FakeResp:
            http_calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
            return _FakeResp()

    b_b4 = object.__new__(rb.ResearchDataBridge)
    b_b4.cfg = SimpleNamespace(
        ai_finance_config=cfg_file,
        research_host_url="http://127.0.0.1:8951",
        research_host_token="rh-tok-test",
        research_host_admin_token="rh-adm-test",
        admin_token="br-adm-test",
    )
    b_b4._research_host_http = _FakeSharedHttp()
    b_b4._effective_capability_env = lambda: {"APP_ENV": "dalton"}
    b_b4._resolve_cutover_state = lambda: "b4_forwarding"

    code_b4, payload_b4 = asyncio.run(b_b4.handle_ai_finance_prepare_probe({}))
    assert code_b4 == 200, payload_b4
    assert payload_b4["ok"] is True
    assert payload_b4["config_loaded"] is True
    assert payload_b4["transport_target"] == "research_host_8951"
    assert len(http_calls) == 1
    assert http_calls[0]["url"] == "http://127.0.0.1:8951/mcp/alphaengine"
    assert http_calls[0]["headers"].get("X-Dalton-Ops-Controlled-Probe") == "1"
    assert list(state_root.rglob("*")) == [], "prepare-probe must never write under state_root"

    # 2) b3b_steady -> real _ai_finance_transport calls local bridge.handle_tools_call
    local_calls: list[dict[str, Any]] = []

    async def _fake_local_tools_call(
        req_id: str,
        params: dict[str, Any],
        *,
        caller_identity: dict[str, str],
        is_controlled_probe: bool | None = None,
    ) -> dict[str, Any]:
        local_calls.append(
            {
                "req_id": req_id,
                "params": params,
                "caller_identity": caller_identity,
                "is_controlled_probe": is_controlled_probe,
            }
        )
        return ready_envelope

    b_b3b = object.__new__(rb.ResearchDataBridge)
    b_b3b.cfg = SimpleNamespace(ai_finance_config=cfg_file)
    b_b3b._effective_capability_env = lambda: {"APP_ENV": "dalton"}
    b_b3b._resolve_cutover_state = lambda: "b3b_steady"
    b_b3b.handle_tools_call = _fake_local_tools_call  # type: ignore[method-assign]

    code_b3b, payload_b3b = asyncio.run(b_b3b.handle_ai_finance_prepare_probe({}))
    assert code_b3b == 200, payload_b3b
    assert payload_b3b["ok"] is True
    assert payload_b3b["transport_target"] == "legacy_bridge_8960"
    assert len(local_calls) == 1
    assert local_calls[0]["params"]["arguments"]["route"] == "alphaengine"
    assert local_calls[0]["params"]["arguments"]["operation"] == "auth_status"
    assert list(state_root.rglob("*")) == []

    # 3) Corrupt DALTON_AI_FINANCE_CONFIG -> returns 503 config_invalid (not masked by 409!)
    bad_cfg = tmp_path / "bad_ai_fin_config.json"
    bad_cfg.write_text('{"unknown_key": true}', encoding="utf-8")
    b_bad = object.__new__(rb.ResearchDataBridge)
    b_bad.cfg = SimpleNamespace(ai_finance_config=bad_cfg)
    code_bad, payload_bad = asyncio.run(b_bad.handle_ai_finance_prepare_probe({}))
    assert code_bad == 503 and payload_bad["code"] == "config_invalid", payload_bad

    # 4) probe-services enforces expected transport_target per target mode
    h = _build_b4_harness(tmp_path / "probe_target_check")
    st = json.loads(h["state_file"].read_text(encoding="utf-8"))
    st["bridge_mcp_mode"] = "forward_migrated"
    st["ae_holder"] = "research_host_8951"
    h["state_file"].write_text(json.dumps(st), encoding="utf-8")
    r_wrong = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "probe-services",
            "--repo",
            str(h["repo"]),
            "--home",
            str(h["home"]),
            "--target",
            "batch4",
            "--retries",
            "1",
            "--json",
        ],
        env={**h["env"], "FAKE_AI_FINANCE_PROBE_TARGET": "legacy_bridge_8960"},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_wrong.returncode == 1
    out_p = json.loads(r_wrong.stdout)
    ai_p = next(p for p in out_p["probes"] if p["probe"] == "ai_finance_prepare")
    assert ai_p["status"] == "fail" and "research_host_8951" in ai_p["detail"]


def test_forwarding_exit_requires_complete_14d_baseline_and_lists_gaps(tmp_path: Path) -> None:
    """Lead #3 & Codex C2-8:
    - Captures B4 completion baseline so pre-cutover B3b forwarding counts never pollute B4's 14-day delta.
    - Passes across bridge restarts when 14 days have complete continuous sampling and zero real delta.
    - Fails and lists explicit gaps/errors on ANY missing sampling window, unobserved_seconds growth,
      effective coverage shortfall, metrics reset (t_metrics_live discontinuity), missing counter fields,
      unreadable file, stale tail, uncollected restart, or non-zero real forwarding delta.
    """
    h = _build_b4_harness(tmp_path)
    h["baseline_file"].write_text(
        json.dumps({"active_batch": "b4", "rollback_snapshot_dir": "/tmp/snap", "pending_transition": None}),
        encoding="utf-8",
    )
    h["journal_file"].write_text(
        json.dumps({"operation": "switch_b4", "operation_id": "sw4-exit-test", "completed": True}),
        encoding="utf-8",
    )

    t_live = "2026-11-20T00:00:00+00:00"
    t_b4_done = "2026-11-29T00:00:00+00:00"
    t_14d = "2026-12-13T00:05:00+00:00"  # 14d + 5m after B4 completion
    span_s = 14 * 86400.0 + 300.0

    # Pre-cutover B3b already accumulated real forwarded calls (company-wiki=42, wiki ingest=7)
    obs_at_b4_done = _make_passing_short_obs(
        t_metrics_live=t_live,
        last_sample_at=t_b4_done,
        effective_seconds=777600.0,
        unobserved_seconds=120.0,
    )
    obs_at_b4_done["total_samples"] = 1000
    obs_at_b4_done["services"]["legacy_bridge_8960"]["last_boot_id"] = "boot-b4-01"
    obs_at_b4_done["services"]["legacy_bridge_8960"]["boot_changes"] = 1
    obs_at_b4_done["services"]["legacy_bridge_8960"]["reconciled_boot_changes"] = 1
    obs_at_b4_done["services"]["legacy_bridge_8960"]["unreconciled_boot_change_count"] = 0
    obs_at_b4_done["services"]["legacy_bridge_8960"]["unreconciled_boot_changes"] = []
    obs_at_b4_done["services"]["legacy_bridge_8960"]["counter_regressions"] = []
    obs_at_b4_done["services"]["legacy_bridge_8960"]["accumulated"] = {
        "legacy_forwarded_calls_by_route": {"company-wiki": {"real": 42, "probe": 5, "failures": 0}},
        "legacy_forwarded_ingests_by_target": {"wiki": {"real": 7, "probe": 2, "failures": 0}, "sales-notes": {"real": 0, "probe": 2, "failures": 0}},
    }
    h["short_obs_file"].write_text(json.dumps(obs_at_b4_done), encoding="utf-8")

    # 1) Record B4 forwarding baseline at Step 10
    r_rec = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "record-b4-forwarding-baseline",
            "--repo",
            str(h["repo"]),
            "--short-observation-file",
            str(h["short_obs_file"]),
            "--print-json",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert r_rec.returncode == 0, r_rec.stdout + r_rec.stderr
    fwd_base_path = h["repo"] / preflight.DEFAULT_B4_FORWARDING_BASELINE_REL_PATH
    assert fwd_base_path.is_file()
    # Pin recorded_at to t_b4_done for deterministic 14-day window test
    fb_obj = json.loads(fwd_base_path.read_text(encoding="utf-8"))
    fb_obj["recorded_at"] = t_b4_done
    fwd_base_path.write_text(json.dumps(fb_obj), encoding="utf-8")

    def _make_clean_14d_obs() -> dict[str, Any]:
        o = json.loads(json.dumps(obs_at_b4_done))
        o["last_sample_at"] = t_14d
        o["last_sample_valid"] = True
        o["total_samples"] = 21000
        o["effective_observation_seconds"] = 777600.0 + span_s
        o["unobserved_seconds"] = 120.0
        o["unobserved_windows"] = []
        # Bridge restarted twice during 14 days (boot_changes 1 -> 3) WITH full boot_id reconciliation, 0 new real calls!
        o["services"]["legacy_bridge_8960"]["boot_changes"] = 3
        o["services"]["legacy_bridge_8960"]["reconciled_boot_changes"] = 3
        o["services"]["legacy_bridge_8960"]["unreconciled_boot_change_count"] = 0
        o["services"]["legacy_bridge_8960"]["unreconciled_boot_changes"] = []
        o["services"]["legacy_bridge_8960"]["counter_regressions"] = []
        o["services"]["legacy_bridge_8960"]["last_boot_id"] = "boot-b4-03"
        o["services"]["legacy_bridge_8960"]["last_raw_counters"] = {
            "legacy_forwarded_calls_by_route": {},
            "legacy_forwarded_ingests_by_target": {"wiki": {"real": 0, "probe": 1}, "sales-notes": {"real": 0, "probe": 1}},
        }
        return o

    st = json.loads(h["state_file"].read_text(encoding="utf-8"))
    st["bridge_boot_id"] = "boot-b4-03"
    h["state_file"].write_text(json.dumps(st), encoding="utf-8")

    def _run_exit_check() -> tuple[int, dict[str, Any]]:
        r = subprocess.run(
            [
                sys.executable,
                str(PREFLIGHT_PY),
                "check-forwarding-exit",
                "--repo",
                str(h["repo"]),
                "--short-observation-file",
                str(h["short_obs_file"]),
                "--min-days",
                "14",
                "--now-iso",
                "2026-12-13T00:06:00+00:00",
                "--json",
            ],
            env=h["env"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return r.returncode, json.loads(r.stdout)

    # 2) Clean 14 days (with B3b baseline 42/7 + 2 restarts + 0 B4 delta) -> PASSES!
    h["short_obs_file"].write_text(json.dumps(_make_clean_14d_obs()), encoding="utf-8")
    rc_ok, rep_ok = _run_exit_check()
    assert rc_ok == 0 and rep_ok["ok"] is True and rep_ok["gaps"] == [] and rep_ok["errors"] == [], rep_ok

    # 3) Missing sampling window in 14d -> FAILS and lists gap
    o_gap = _make_clean_14d_obs()
    o_gap["unobserved_seconds"] = 720.0
    o_gap["effective_observation_seconds"] -= 600.0
    o_gap["unobserved_windows"] = [
        {"start": "2026-12-05T10:00:00+00:00", "end": "2026-12-05T10:10:00+00:00", "duration_seconds": 600.0, "reason": "gap_exceeded"}
    ]
    h["short_obs_file"].write_text(json.dumps(o_gap), encoding="utf-8")
    rc_g, rep_g = _run_exit_check()
    assert rc_g == 1 and rep_g["eligible"] is False
    assert any(g["kind"] == "unobserved_window" for g in rep_g["gaps"]), rep_g

    # 4) Cross-restart discontinuity (t_metrics_live reset) -> FAILS
    o_reset = _make_clean_14d_obs()
    o_reset["t_metrics_live"] = "2026-12-01T00:00:00+00:00"
    h["short_obs_file"].write_text(json.dumps(o_reset), encoding="utf-8")
    rc_r, rep_r = _run_exit_check()
    assert rc_r == 1 and any("discontinuity" in e for e in rep_r["errors"]), rep_r

    # 5) Missing accumulated counter map (must NEVER default to empty zero!) -> FAILS
    o_missing = _make_clean_14d_obs()
    del o_missing["services"]["legacy_bridge_8960"]["accumulated"]["legacy_forwarded_calls_by_route"]
    h["short_obs_file"].write_text(json.dumps(o_missing), encoding="utf-8")
    rc_m, rep_m = _run_exit_check()
    assert rc_m == 1 and any("legacy_forwarded_calls_by_route" in e for e in rep_m["errors"]), rep_m

    # 6) Corrupt / unreadable short_observation_metrics.json -> FAILS
    h["short_obs_file"].write_text("{corrupt-json", encoding="utf-8")
    rc_c, rep_c = _run_exit_check()
    assert rc_c == 1 and any("unreadable/corrupt" in e for e in rep_c["errors"]), rep_c

    # 7) Non-zero real forwarding delta during B4 window -> FAILS
    o_nz = _make_clean_14d_obs()
    o_nz["services"]["legacy_bridge_8960"]["accumulated"]["legacy_forwarded_calls_by_route"]["company-wiki"]["real"] = 43
    h["short_obs_file"].write_text(json.dumps(o_nz), encoding="utf-8")
    rc_nz, rep_nz = _run_exit_check()
    assert rc_nz == 1 and rep_nz["nonzero_real_calls_delta"] == {"company-wiki": 1}, rep_nz

    # 8) Stale tail gap (last_sample_at > 300s behind now) -> FAILS and lists stale_tail_gap
    o_stale = _make_clean_14d_obs()
    o_stale["last_sample_at"] = "2026-12-12T23:00:00+00:00"
    h["short_obs_file"].write_text(json.dumps(o_stale), encoding="utf-8")
    rc_s, rep_s = _run_exit_check()
    assert rc_s == 1 and any(g["kind"] == "stale_tail_gap" for g in rep_s["gaps"]), rep_s


def test_check_bridge_sh_forward_migrated_requires_admin_tokens_and_prints_alphaengine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex C2-10 & Grok G2-5: `check_bridge.sh --mode forward-migrated` fails explicitly when
    either DALTON_RESEARCH_ADMIN_TOKEN or DALTON_BRIDGE_ADMIN_TOKEN is missing (socket-free offline check),
    and logs the actual probed route (`alphaengine search_library`) on success."""
    from io import BytesIO
    import urllib.error
    import urllib.request

    src = CHECK_BRIDGE_SH.read_text(encoding="utf-8")
    assert "forwarded alphaengine search_library OK" in src
    assert "forwarded company-wiki OK" not in src
    assert "assert rh_admin_tok" in src
    assert "assert bridge_admin_tok" in src

    m = re.search(r"<<'PY'\n(.*?)\nPY\s*$", src, re.DOTALL)
    assert m is not None
    py_code = m.group(1)

    class _FakeResp:
        def __init__(self, status: int, body: dict[str, Any]) -> None:
            self.status = status
            self._raw = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

    def _fake_urlopen(req: Any, timeout: float = 10.0) -> Any:
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        if url.endswith("/mcp/invalid-token-probe"):
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, BytesIO(b'{"error":"Unauthorized"}'))
        if url.endswith("/healthz"):
            return _FakeResp(200, {"ok": True, "draining": False, "mcp_mode": "forward_migrated", "server_version": "test"})
        if url.endswith("/ingest/wiki") or url.endswith("/ingest/sales-notes"):
            return _FakeResp(200, {"ok": True, "status": "preview", "dry_run": True})
        body = json.loads((req.data or b"{}").decode("utf-8"))
        method = body.get("method")
        if method == "tools/list":
            return _FakeResp(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": body.get("id", 1),
                    "result": {
                        "tools": [
                            {"name": "research", "inputSchema": {"properties": {"route": {"enum": ["alphaengine"]}}}},
                            {"name": "finance", "inputSchema": {"properties": {"route": {"enum": ["estimates"]}}}},
                            {"name": "macro", "inputSchema": {"properties": {"route": {"enum": ["fred"]}}}},
                            {"name": "news", "inputSchema": {"properties": {"route": {"enum": []}}}},
                            {"name": "community", "inputSchema": {"properties": {"route": {"enum": ["xueqiu"]}}}},
                            {"name": "catalog", "inputSchema": {"properties": {}}},
                        ]
                    },
                },
            )
        t_name = (body.get("params") or {}).get("name")
        if t_name == "catalog":
            return _FakeResp(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": body.get("id", 1),
                    "result": {"isError": True, "content": [{"type": "text", "text": json.dumps({"ok": False, "error_code": "route_migrated"})}]},
                },
            )
        return _FakeResp(
            200,
            {
                "jsonrpc": "2.0",
                "id": body.get("id", 1),
                "result": {"content": [{"type": "text", "text": json.dumps({"ok": True, "_sources": [{"document_id": "d1"}]})}]},
            },
        )

    fake_open = create_autospec(urllib.request.urlopen, side_effect=_fake_urlopen)
    fake_lctl_bin = tmp_path / "fake_launchctl_bin"
    fake_lctl_bin.mkdir(exist_ok=True)
    fake_lctl = fake_lctl_bin / "launchctl"
    fake_lctl.write_text(_FAKE_LAUNCHCTL_BRIDGE_LOADED, encoding="utf-8")
    fake_lctl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_lctl_bin}:{os.environ.get('PATH', '')}")
    monkeypatch.setattr(urllib.request, "urlopen", fake_open)
    monkeypatch.delenv("DALTON_BRIDGE_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))

    for missing_key in ("DALTON_RESEARCH_ADMIN_TOKEN", "DALTON_BRIDGE_ADMIN_TOKEN"):
        case_dir = tmp_path / f"missing_{missing_key}"
        case_dir.mkdir()
        br_env = case_dir / "bridge.env"
        rh_env = case_dir / "rh.env"
        br_lines = ["DALTON_BRIDGE_TOKEN=tok-1"]
        rh_lines = ["DALTON_RESEARCH_HOST_TOKEN=tok-1"]
        if missing_key != "DALTON_BRIDGE_ADMIN_TOKEN":
            br_lines.append("DALTON_BRIDGE_ADMIN_TOKEN=br-adm-1")
        if missing_key != "DALTON_RESEARCH_ADMIN_TOKEN":
            rh_lines.append("DALTON_RESEARCH_ADMIN_TOKEN=rh-adm-1")
        br_env.write_text("\n".join(br_lines) + "\n", encoding="utf-8")
        rh_env.write_text("\n".join(rh_lines) + "\n", encoding="utf-8")

        monkeypatch.setattr(
            sys,
            "argv",
            ["check_bridge.sh", str(br_env), str(rh_env), str(case_dir), "forward-migrated"],
        )
        with pytest.raises(AssertionError, match=missing_key):
            exec(compile(py_code, str(CHECK_BRIDGE_SH), "exec"), {"__name__": "__main__"})


def test_inspect_alphaengine_lock_strict_uses_shared_lock_probe(tmp_path: Path) -> None:
    """Grok G2-6: `_inspect_alphaengine_lock_strict` probes with LOCK_SH|LOCK_NB so read-only
    preflight/dry-run does not acquire an exclusive lock on an idle lock file while still detecting LOCK_EX."""
    import fcntl

    cache_db = tmp_path / "alphaengine_search_cache.sqlite3"
    lock_file = tmp_path / ".alphaengine.owner.lock"
    lock_file.write_text('{"service": "legacy_bridge_8960"}\n', encoding="utf-8")

    # 1) When another reader holds LOCK_SH, _inspect_alphaengine_lock_strict sees locked=False (non-conflicting shared probe!)
    fd_sh = os.open(str(lock_file), os.O_RDONLY)
    try:
        fcntl.flock(fd_sh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        info_sh = preflight._inspect_alphaengine_lock_strict(cache_db, repo_root=REPO_ROOT)
        assert info_sh["error"] is None
        assert info_sh["locked"] is False
    finally:
        fcntl.flock(fd_sh, fcntl.LOCK_UN)
        os.close(fd_sh)

    # 2) When a real holder holds LOCK_EX in another process, _inspect_alphaengine_lock_strict sees locked=True!
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import fcntl, sys, time; "
                "fh = open(sys.argv[1], 'r+'); "
                "fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB); "
                "print('LOCKED', flush=True); "
                "time.sleep(10)"
            ),
            str(lock_file),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == "LOCKED"
        info_ex = preflight._inspect_alphaengine_lock_strict(cache_db, repo_root=REPO_ROOT)
        assert info_ex["error"] is None
        assert info_ex["locked"] is True
        assert info_ex["meta_service"] == "legacy_bridge_8960"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# Round 4 regression & security tests (Codex C3-1..C3-13, Grok G3-1..G3-3)
# ---------------------------------------------------------------------------


def test_preflight_batch4_launchctl_getenv_unset_nonzero_passes_and_real_stderr_fails(
    tmp_path: Path,
) -> None:
    """Grok G3-1:
    1) Unset keys causing `launchctl getenv <KEY>` to exit non-zero with empty stdout/stderr MUST pass `--batch4`.
    2) Real `launchctl` read errors (non-empty stderr or missing binary rc=127) MUST fail `cutover_mode_and_env_conflicts`.
    """
    h = _build_b4_harness(tmp_path)

    # 1) Default fake_launchctl exits 1 with empty stdout/stderr for unset keys -> --batch4 MUST pass!
    r_ok = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "--batch4",
            "--repo",
            str(h["repo"]),
            "--home",
            str(h["home"]),
            "--plan-file",
            str(h["plan_file"]),
            "--short-observation-file",
            str(h["short_obs_file"]),
            "--report-json",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr
    rep_ok = json.loads(r_ok.stdout)
    assert rep_ok["ok"] is True

    # 2) Real stderr error from launchctl getenv -> MUST fail cutover_mode_and_env_conflicts
    r_err = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "--batch4",
            "--repo",
            str(h["repo"]),
            "--home",
            str(h["home"]),
            "--plan-file",
            str(h["plan_file"]),
            "--short-observation-file",
            str(h["short_obs_file"]),
            "--report-json",
        ],
        env={**h["env"], "FAKE_LAUNCHCTL_GETENV_ERR": "launchd domain unavailable"},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_err.returncode != 0
    by_name_err = {c["check"]: c for c in json.loads(r_err.stdout)["checks"]}
    assert by_name_err["cutover_mode_and_env_conflicts"]["status"] == "fail"
    assert "launchd domain unavailable" in by_name_err["cutover_mode_and_env_conflicts"]["detail"]

    # 3) Missing launchctl binary (rc=127) -> MUST fail cutover_mode_and_env_conflicts
    r_miss = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "--batch4",
            "--repo",
            str(h["repo"]),
            "--home",
            str(h["home"]),
            "--plan-file",
            str(h["plan_file"]),
            "--short-observation-file",
            str(h["short_obs_file"]),
            "--report-json",
        ],
        env={**h["env"], "LAUNCHCTL_BIN": str(tmp_path / "nonexistent-launchctl")},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_miss.returncode != 0
    by_name_miss = {c["check"]: c for c in json.loads(r_miss.stdout)["checks"]}
    assert by_name_miss["cutover_mode_and_env_conflicts"]["status"] == "fail"
    assert "command not found" in by_name_miss["cutover_mode_and_env_conflicts"]["detail"]


def test_rollback_guard_interrupted_registration_rerun_post_rollback_reswitch_and_missing_evidence(
    tmp_path: Path,
) -> None:
    """Lead #1, Codex C3-1, C3-2, Grok G3-2:
    1) Early rollback interrupted BETWEEN writing rollback_b4 journal and rewriting pending_transition
       can be rerun with the original command (and rejects unrelated operation_id).
    2) After a prior COMPLETED rollback_b4, re-starting Step 2 (baseline-set wrote new pending_transition,
       journal-set not yet run): deploy_main.sh blocks routine deploy, while rollback_batch4_connectors.sh
       succeeds and converges back to b3b_steady (no deadlock).
    3) Steady active_batch=b4 without matching switch_b4 evidence (missing journal, missing completed,
       wrong batch op, missing operation_id, or missing snapshot_dir) is strictly rejected.
    """
    # Part 1: Early rollback interrupted between journal write and pending_transition write
    h1 = _build_b4_harness(tmp_path / "mid_reg_early")
    snap1 = _create_b4_pre_snapshot(h1)
    h1["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b3b",
                "rollback_snapshot_dir": None,
                "pending_transition": {
                    "op": "switch",
                    "from_batch": "b3b",
                    "to_batch": "b4",
                    "snapshot_dir": str(snap1),
                    "operation_id": "sw4-early-reg-1",
                },
            }
        ),
        encoding="utf-8",
    )
    # Simulate interruption right after first atomic write (journal updated to rollback_b4 with previous_operation_id)
    h1["journal_file"].write_text(
        json.dumps(
            {
                "operation": "rollback_b4",
                "operation_id": "rb4-mid-reg-1",
                "previous_operation_id": "sw4-early-reg-1",
                "origin_transition": "b3b->b4",
                "snapshot_dir": str(snap1),
                "phase": "closing_gate",
                "completed": False,
                "gate_state": "closed",
            }
        ),
        encoding="utf-8",
    )
    adm1 = json.loads(h1["adm_file"].read_text(encoding="utf-8"))
    adm1["paused"] = True
    adm1["pause_host_direct"] = True
    h1["adm_file"].write_text(json.dumps(adm1), encoding="utf-8")

    # Unrelated operation_id MUST still be rejected
    ok_bad_id, _, errs_bad_id = preflight.verify_rollback_target(
        repo_root=h1["repo"],
        script_name="rollback_batch4_connectors.sh",
        snapshot_dir=snap1,
        operation_id="unrelated-op-999",
    )
    assert not ok_bad_id and any("operation_id mismatch" in e for e in errs_bad_id), errs_bad_id

    # Both the rollback op_id and the linked original switch op_id are accepted for the same operation chain
    for valid_id in ("rb4-mid-reg-1", "sw4-early-reg-1", None):
        ok_good, info_good, errs_good = preflight.verify_rollback_target(
            repo_root=h1["repo"],
            script_name="rollback_batch4_connectors.sh",
            snapshot_dir=snap1,
            operation_id=valid_id,
        )
        assert ok_good, errs_good
        assert info_good["early_rollback_registration_interrupted"] is True
        assert info_good["operation_id"] == "rb4-mid-reg-1"
        assert info_good["previous_operation_id"] == "sw4-early-reg-1"

    # Rerunning the original rollback command converges cleanly to b3b_steady without teardown!
    r1 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap1), "--skip-idle-wait", "--no-db-lock"],
        env=h1["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert "ROLLBACK_B4_OK" in r1.stdout
    assert json.loads(h1["baseline_file"].read_text(encoding="utf-8"))["pending_transition"] is None
    assert json.loads(h1["adm_file"].read_text(encoding="utf-8"))["paused"] is False
    j1_after = json.loads(h1["journal_file"].read_text(encoding="utf-8"))
    assert j1_after["operation"] == "rollback_b4"
    assert j1_after["operation_id"] == "rb4-mid-reg-1"
    assert j1_after["completed"] is True

    # Part 2 (Grok G3-2): Prior COMPLETED rollback_b4 left old operation_id & snapshot_dir in journal;
    # operator starts a SECOND switch_b4, Step 2 baseline-set writes new pending_transition, then fails before journal-set.
    h2 = _build_b4_harness(tmp_path / "post_rb_reswitch_step2")
    snap_old = _create_b4_pre_snapshot(h2)
    time.sleep(1.1)
    snap_new = _create_b4_pre_snapshot(h2)
    assert snap_old != snap_new

    # Journal holds completed prior rollback_b4 pointing at snap_old & rb4-prev-completed
    h2["journal_file"].write_text(
        json.dumps(
            {
                "operation": "rollback_b4",
                "operation_id": "rb4-prev-completed",
                "snapshot_dir": str(snap_old),
                "phase": "completed",
                "completed": True,
                "gate_state": "open",
            }
        ),
        encoding="utf-8",
    )
    # Step 2 baseline-set wrote new pending_transition for second switch attempt
    h2["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b3b",
                "rollback_snapshot_dir": None,
                "legacy_8943_rollback_retired": True,
                "pending_transition": {
                    "op": "switch",
                    "from_batch": "b3b",
                    "to_batch": "b4",
                    "snapshot_dir": str(snap_new),
                    "operation_id": "sw4-second-attempt",
                },
            }
        ),
        encoding="utf-8",
    )

    # Routine deploy_main.sh guard blocks while pending_transition is non-null
    r_deploy_blocked = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f'DALTON_REPO_ROOT="{h2["repo"]}" DALTON_DEPLOY_LIB_ONLY=1 source "{DEPLOY_MAIN_SH}" && _check_connectors_cutover_guard',
        ],
        env=h2["env"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert r_deploy_blocked.returncode != 0

    # Passing stale snap_old is still rejected, while passing snap_new succeeds and clears pending_transition!
    ok_old, _, _ = preflight.verify_rollback_target(
        repo_root=h2["repo"],
        script_name="rollback_batch4_connectors.sh",
        snapshot_dir=snap_old,
    )
    assert not ok_old

    r2 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap_new), "--skip-idle-wait", "--no-db-lock"],
        env=h2["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert "ROLLBACK_B4_OK" in r2.stdout
    assert json.loads(h2["baseline_file"].read_text(encoding="utf-8"))["pending_transition"] is None
    # After rollback converges, routine deploy_main.sh guard unblocks!
    r_deploy_ok = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f'DALTON_REPO_ROOT="{h2["repo"]}" DALTON_DEPLOY_LIB_ONLY=1 source "{DEPLOY_MAIN_SH}" && _check_connectors_cutover_guard',
        ],
        env=h2["env"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert r_deploy_ok.returncode == 0, r_deploy_ok.stderr

    # Part 3 (Codex C3-2): active_batch=b4 with pending=None MUST reject missing/incomplete/mismatched journal evidence
    h3 = _build_b4_harness(tmp_path / "missing_evidence")
    snap3 = _create_b4_pre_snapshot(h3)
    h3["baseline_file"].write_text(
        json.dumps({"active_batch": "b4", "rollback_snapshot_dir": str(snap3), "pending_transition": None}),
        encoding="utf-8",
    )
    bad_journals: list[dict[str, Any] | None] = [
        None,  # journal missing
        {"operation": "switch_b4", "operation_id": "sw4-no-comp", "snapshot_dir": str(snap3)},  # missing completed
        {"operation": "deploy", "operation_id": "dep-1", "snapshot_dir": str(snap3), "completed": True},  # other op
        {"operation": "switch_b4", "snapshot_dir": str(snap3), "completed": True},  # missing operation_id
        {"operation": "switch_b4", "operation_id": "sw4-no-snap", "completed": True},  # missing snapshot_dir
    ]
    for bad_j in bad_journals:
        if bad_j is None:
            h3["journal_file"].unlink(missing_ok=True)
        else:
            h3["journal_file"].write_text(json.dumps(bad_j), encoding="utf-8")
        ok_ev, _, errs_ev = preflight.verify_rollback_target(
            repo_root=h3["repo"],
            script_name="rollback_batch4_connectors.sh",
            snapshot_dir=snap3,
        )
        assert not ok_ev, f"expected rejection for journal={bad_j!r}, got ok"
        assert errs_ev


def test_rollback_b4_explicit_archive_rerun_skips_rolled_back_and_rejects_wrong_archive_before_teardown(
    tmp_path: Path,
) -> None:
    """Lead #1, Codex C3-3, Grok G3-3:
    1) Rerunning the ORIGINAL Chapter 3 command WITH explicit `--archive` and `--plan-file` after
       migration is already `rolled_back` (Breakpoint #3) MUST NOT tear down services or re-run `--rollback`.
    2) Passing a wrong/tampered archive, mismatched plan_id, or mismatched `automation_migration_operation_id`
       MUST fail closed BEFORE stopping `:8951` or `:8960`.
    """
    # Part 1: Breakpoint #3 rerun WITH explicit --archive and --plan-file when already rolled_back
    h1 = _build_b4_harness(tmp_path / "bp3_explicit_archive_rerun")
    snap1 = _create_b4_pre_snapshot(h1)
    arch1 = h1["cutover_dir"] / "automation-instructions-b4-archive-plan-b4-001.json"
    _write_valid_migration_archive(arch1, [h1["plan_file"]])
    h1["baseline_file"].write_text(
        json.dumps({"active_batch": "b3b", "rollback_snapshot_dir": None, "pending_transition": None}),
        encoding="utf-8",
    )
    h1["journal_file"].write_text(
        json.dumps(
            {
                "operation": "rollback_b4",
                "operation_id": "rb4-bp3-exp",
                "previous_operation_id": "sw4-bp3-exp",
                "snapshot_dir": str(snap1),
                "phase": "reopening_gate",
                "completed": False,
                "automation_migration_operation_id": "sw4-bp3-exp",
                "automation_migration_plan_id": "plan-b4-001",
                "automation_migration_state": "rolled_back",
                "automation_migration_archive": str(arch1),
                "automation_migration_plan_files": [str(h1["plan_file"])],
            }
        ),
        encoding="utf-8",
    )
    adm1 = json.loads(h1["adm_file"].read_text(encoding="utf-8"))
    adm1["paused"] = True
    adm1["pause_host_direct"] = True
    h1["adm_file"].write_text(json.dumps(adm1), encoding="utf-8")

    r1 = subprocess.run(
        [
            "/bin/bash",
            str(ROLLBACK_B4_SH),
            str(snap1),
            "--archive",
            str(arch1),
            "--plan-file",
            str(h1["plan_file"]),
            "--skip-idle-wait",
            "--no-db-lock",
        ],
        env=h1["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert "skipping repeat DB rollback/teardown" in r1.stdout
    assert "converging directly to gate reopen" in r1.stdout
    assert not h1["migrate_log"].exists(), "must NOT re-run migrate --rollback when state is rolled_back"
    st1 = json.loads(h1["state_file"].read_text(encoding="utf-8"))
    assert "bootout:com.dalton.research-host" not in st1["events"]
    assert "bootout:com.dalton.researchdata-bridge" not in st1["events"]
    assert json.loads(h1["adm_file"].read_text(encoding="utf-8"))["paused"] is False

    # Part 2: Wrong archive (tampered SHA-256) rejected BEFORE teardown
    h2 = _build_b4_harness(tmp_path / "wrong_archive")
    snap2 = _create_b4_pre_snapshot(h2)
    arch2 = h2["cutover_dir"] / "automation-instructions-b4-archive-plan-b4-001.json"
    arch_obj = _write_valid_migration_archive(arch2, [h2["plan_file"]])
    arch_obj["archive_sha256"] = "0" * 64
    arch2.write_text(json.dumps(arch_obj), encoding="utf-8")
    _set_b4_steady_state(
        h2,
        snap2,
        op_id="sw4-wrong-arch",
        journal_extra={
            "automation_migration_operation_id": "sw4-wrong-arch",
            "automation_migration_plan_id": "plan-b4-001",
            "automation_migration_state": "applied",
            "automation_migration_archive": str(arch2),
            "automation_migration_plan_files": [str(h2["plan_file"])],
        },
    )
    h2["set_ae_lock"]("research_host_8951")
    r2 = subprocess.run(
        [
            "/bin/bash",
            str(ROLLBACK_B4_SH),
            str(snap2),
            "--archive",
            str(arch2),
            "--plan-file",
            str(h2["plan_file"]),
            "--skip-idle-wait",
            "--no-db-lock",
        ],
        env=h2["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r2.returncode != 0
    assert "verify-migration-archive" in r2.stderr
    st2 = json.loads(h2["state_file"].read_text(encoding="utf-8"))
    assert "bootout:com.dalton.research-host" not in st2["events"]
    assert "bootout:com.dalton.researchdata-bridge" not in st2["events"]

    # Part 3: Mismatched automation_migration_operation_id rejected BEFORE teardown
    h3 = _build_b4_harness(tmp_path / "wrong_mig_op_id")
    snap3 = _create_b4_pre_snapshot(h3)
    arch3 = h3["cutover_dir"] / "automation-instructions-b4-archive-plan-b4-001.json"
    _write_valid_migration_archive(arch3, [h3["plan_file"]])
    _set_b4_steady_state(
        h3,
        snap3,
        op_id="sw4-current-op",
        journal_extra={
            "automation_migration_operation_id": "sw4-older-different-op",
            "automation_migration_plan_id": "plan-b4-001",
            "automation_migration_state": "applied",
            "automation_migration_archive": str(arch3),
            "automation_migration_plan_files": [str(h3["plan_file"])],
        },
    )
    h3["set_ae_lock"]("research_host_8951")
    r3 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap3), "--skip-idle-wait", "--no-db-lock"],
        env=h3["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r3.returncode != 0
    assert "verify-migration-operation-id" in r3.stderr
    st3 = json.loads(h3["state_file"].read_text(encoding="utf-8"))
    assert "bootout:com.dalton.research-host" not in st3["events"]
    assert "bootout:com.dalton.researchdata-bridge" not in st3["events"]


def test_rollback_b4_signal_corrupt_receipt_and_pre_gate_registration_failure_report_gate_state(
    tmp_path: Path,
) -> None:
    """Codex C3-4:
    1) Zero-update receipt with `null` numeric field fails cleanly with GATE STATE: CLOSED (never silent crash).
    2) Sending SIGTERM after gate close reports GATE STATE: CLOSED & next command to stderr and handoff-journal.json.
    3) Pre-gate registration failure reports GATE STATE: OPEN and does NOT suggest force-closing the gate first.
    """
    # Part 1: Corrupt zero-update receipt (updated_count: null)
    h1 = _build_b4_harness(tmp_path / "corrupt_receipt")
    snap1 = _create_b4_pre_snapshot(h1)
    bad_rec = h1["cutover_dir"] / "bad-receipt.json"
    bad_rec.write_text(
        json.dumps({"plan_id": "plan-b4-001", "archive_path": None, "updated_count": None, "skipped_already_migrated_count": 0}),
        encoding="utf-8",
    )
    _set_b4_steady_state(
        h1,
        snap1,
        op_id="sw4-corrupt-rec",
        journal_extra={
            "automation_migration_operation_id": "sw4-corrupt-rec",
            "automation_migration_plan_id": "plan-b4-001",
            "automation_migration_state": "applied",
            "automation_migration_archive": str(h1["cutover_dir"] / "no-such-archive.json"),
            "automation_migration_receipt": str(bad_rec),
            "automation_migration_plan_files": [str(h1["plan_file"])],
        },
    )
    h1["set_ae_lock"]("research_host_8951")
    r1 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap1), "--skip-idle-wait", "--no-db-lock"],
        env=h1["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r1.returncode != 0
    assert "GATE STATE: OPEN" in r1.stderr
    assert "REJECTED BEFORE STATE CHANGE" in r1.stderr
    assert "verify-migration-receipt" in r1.stderr
    assert json.loads(h1["adm_file"].read_text(encoding="utf-8"))["paused"] is False
    j1 = json.loads(h1["journal_file"].read_text(encoding="utf-8"))
    assert j1["operation"] == "switch_b4"
    assert j1["operation_id"] == "sw4-corrupt-rec"

    # Part 2: SIGTERM after gate close reports GATE STATE: CLOSED and persists next_action
    h2 = _build_b4_harness(tmp_path / "sigterm_after_close")
    snap2 = _create_b4_pre_snapshot(h2)
    _set_b4_steady_state(h2, snap2, op_id="sw4-sigterm")
    h2["set_ae_lock"]("research_host_8951")
    # Use a slow wait_backend_idle.sh stub inside a wrapper copy so SIGTERM arrives right after gate close
    slow_idle = tmp_path / "slow_idle"
    slow_idle.mkdir()
    for p in PROD_OPS.glob("*.sh"):
        (slow_idle / p.name).write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
        (slow_idle / p.name).chmod(0o755)
    for p in (PROD_OPS / "preflight.py",):
        (slow_idle / p.name).write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    (slow_idle / "wait_backend_idle.sh").write_text("#!/usr/bin/env bash\nsleep 30\n", encoding="utf-8")
    (slow_idle / "wait_backend_idle.sh").chmod(0o755)

    proc = subprocess.Popen(
        ["/bin/bash", str(slow_idle / "rollback_batch4_connectors.sh"), str(snap2), "--no-db-lock"],
        env=h2["env"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        dl = time.monotonic() + 15.0
        while time.monotonic() < dl:
            if h2["adm_file"].is_file():
                try:
                    if json.loads(h2["adm_file"].read_text(encoding="utf-8")).get("paused") is True:
                        break
                except Exception:
                    pass
            time.sleep(0.1)
        time.sleep(0.3)
        proc.terminate()
        out_sig, err_sig = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
    assert proc.returncode == 143, f"stdout={out_sig}\nstderr={err_sig}"
    assert "GATE STATE: CLOSED" in err_sig, err_sig
    assert "Interrupted by signal TERM" in err_sig, err_sig
    assert "Next command:" in err_sig, err_sig
    j2 = json.loads(h2["journal_file"].read_text(encoding="utf-8"))
    assert j2["gate_state"] == "closed"
    assert "TERM" in str(j2.get("last_error") or "")

    # Part 3: Pre-gate registration failure reports GATE STATE: OPEN without force-close-before-guard command
    h3 = _build_b4_harness(tmp_path / "pre_gate_reg_fail")
    snap3 = _create_b4_pre_snapshot(h3)
    _set_b4_steady_state(h3, snap3, op_id="sw4-pre-gate-fail")
    r3 = subprocess.run(
        [
            "/bin/bash",
            "-c",
            textwrap.dedent(
                f"""\
                set -euo pipefail
                source "{HANDOFF_LIB_SH}"
                rh_paths
                SNAPSHOT_DIR="{snap3}"
                ARCHIVE_FILE=""
                PLAN_FILES=()
                ROLLBACK_RERUN_SCRIPT="scripts/dalton/ops/prod/rollback_batch4_connectors.sh"
                eval "$(sed -n '/^format_rerun_cmd()/,/^fail_gate_state_unknown()/p' "{ROLLBACK_B4_SH}" | sed '$d')"
                fail_pre_gate_registration "1/7 write-pending-transition" "simulated write error"
                """
            ),
        ],
        env=h3["env"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert r3.returncode == 1
    assert "GATE STATE: OPEN" in r3.stderr
    assert "gate-set" not in r3.stderr
    assert "rollback_batch4_connectors.sh" in r3.stderr


def test_forwarding_exit_bridge_restart_pre_restart_traffic_never_lost_and_window_reset_works(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lead #2, Codex C3-5, C3-6:
    End-to-end chain using REAL `ResearchDataBridge` persisted forwarding ledger + REAL
    `export_ops_status.update_short_observation_state()` + `evaluate_b4_forwarding_exit()`:
    1) Pre-restart real traffic on Bridge Boot #1 followed by restart to Boot #2 (in-memory 0) MUST NOT pass:
       - With persisted ledger: Boot #2 exposes `previous_boot_final_counters` -> sampler accumulates real=1 -> blocked!
       - Without persisted ledger (unreconciled restart): sampler records `unreconciled_bridge_restart` gap -> blocked!
    2) Same-boot live counter regression (`live < last_sample`) is rejected.
    3) Stale baseline from a previous `operation_id` is rejected.
    4) Verifiable window reset (`record-b4-forwarding-baseline --reset-window`) preserves `switch_baseline`
       for audit and allows a subsequent clean 14-day window (with reconciled 0-traffic restart) to pass.
    """
    from datetime import datetime, timedelta, timezone

    bridge_mod = _load_module("dalton_bridge_fwd_ledger_r4", REPO_ROOT / "scripts" / "dalton" / "researchdata_bridge.py")
    export_mod = _load_module("dalton_export_ops_r4", PROD_OPS / "export_ops_status.py")

    # Part 1A: Real ResearchDataBridge cross-restart ledger preserves pre-restart traffic across restart!
    ledger_path = tmp_path / "legacy_forwarding_metrics.json"
    monkeypatch.setenv("DALTON_BRIDGE_FORWARDING_METRICS_FILE", str(ledger_path))

    def _make_min_bridge(boot_id: str) -> Any:
        b = bridge_mod.ResearchDataBridge.__new__(bridge_mod.ResearchDataBridge)
        b.cfg = type("Cfg", (), {"cache_dir": tmp_path})()
        b.boot_id = boot_id
        b._legacy_forwarded_calls_by_route = {}
        b._legacy_forwarded_ingests_by_target = {}
        b._forwarding_metrics_lock = __import__("threading").Lock()
        b._forwarding_metrics_persisted = False
        b._previous_boot_id = None
        b._previous_boot_final_counters = None
        b._cumulative_forwarded_calls_by_route = {}
        b._cumulative_forwarded_ingests_by_target = {}
        b._init_forwarding_metrics_ledger()
        return b

    b1 = _make_min_bridge("boot-real-1")
    assert b1._forwarding_metrics_persisted is True

    rh_health = {
        "ok": True,
        "boot_id": "rh-boot-1",
        "draining": False,
        "connector_metrics": {},
        "ingest_metrics": {},
    }

    def _bridge_health(b: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "boot_id": b.boot_id,
            "previous_boot_id": b._previous_boot_id,
            "forwarding_metrics_persisted": b._forwarding_metrics_persisted,
            "previous_boot_final_counters": b.previous_boot_final_counters_snapshot(),
            "forwarding_counters_cumulative": b.cumulative_forwarding_counters_snapshot(),
            "draining": False,
            "route_metrics": {},
            "legacy_forwarded_calls_by_route": b.legacy_forwarded_calls_snapshot(),
            "legacy_forwarded_ingests_by_target": b.legacy_forwarded_ingests_snapshot(),
        }

    t0 = datetime(2026, 11, 29, 0, 0, 0, tzinfo=timezone.utc)
    # Sample 1 (t0 - 1m): open t_metrics_live baseline on boot-real-1; Sample 2 (t0): steady sample at B4 completion
    obs = export_mod.update_short_observation_state(
        None,
        research_host_status=200,
        research_host_health=rh_health,
        legacy_bridge_status=200,
        legacy_bridge_health=_bridge_health(b1),
        now=t0 - timedelta(minutes=1),
    )
    obs = export_mod.update_short_observation_state(
        obs,
        research_host_status=200,
        research_host_health=rh_health,
        legacy_bridge_status=200,
        legacy_bridge_health=_bridge_health(b1),
        now=t0,
    )
    # Set up repo baseline & journal for switch_b4
    h = _build_b4_harness(tmp_path / "fwd_e2e")
    snap = _create_b4_pre_snapshot(h)
    _set_b4_steady_state(h, snap, op_id="sw4-fwd-e2e")
    h["short_obs_file"].write_text(json.dumps(obs), encoding="utf-8")

    # Record baseline at t0 (offline with create_autospec)
    from unittest.mock import create_autospec

    with monkeypatch.context() as mp:
        mp.setenv("CURL_BIN", "")
        fake_http0 = create_autospec(preflight._http_request, return_value=(200, _bridge_health(b1), None))
        mp.setattr(preflight, "_http_request", fake_http0)
        ok_rec, _, errs_rec = preflight.record_b4_forwarding_baseline(
            repo_root=h["repo"],
            short_observation_file=h["short_obs_file"],
            bridge_url="http://127.0.0.1:8960",
        )
    assert ok_rec, errs_rec
    fb_path = h["repo"] / preflight.DEFAULT_B4_FORWARDING_BASELINE_REL_PATH
    fb_doc = json.loads(fb_path.read_text(encoding="utf-8"))
    fb_doc["recorded_at"] = t0.isoformat()
    fb_doc["switch_baseline"]["recorded_at"] = t0.isoformat()
    fb_path.write_text(json.dumps(fb_doc), encoding="utf-8")

    # Now b1 receives 1 REAL forwarded call AFTER sample 1, then gracefully restarts to b2 (b2 has 0 in memory)!
    b1._record_forwarded_call_metric("alphaengine", ok=True, is_probe=False)
    assert b1.finalize_forwarding_metrics_shutdown() is True
    b2 = _make_min_bridge("boot-real-2")
    assert b2.legacy_forwarded_calls_snapshot() == {}
    assert b2.previous_boot_final_counters_snapshot()["boot_id"] == "boot-real-1"
    assert b2.previous_boot_final_counters_snapshot()["clean_shutdown"] is True
    assert b2.previous_boot_final_counters_snapshot()["legacy_forwarded_calls_by_route"]["alphaengine"]["real"] == 1

    # Advance 14 days cleanly via sampler (boot-real-2 has 0 in-memory calls)
    t1 = t0 + timedelta(minutes=2)
    obs = export_mod.update_short_observation_state(
        obs,
        research_host_status=200,
        research_host_health=rh_health,
        legacy_bridge_status=200,
        legacy_bridge_health=_bridge_health(b2),
        now=t1,
    )
    # Sampler MUST have captured pre-restart real=1 from boot-real-1!
    assert obs["services"]["legacy_bridge_8960"]["accumulated"]["legacy_forwarded_calls_by_route"]["alphaengine"]["real"] == 1
    assert obs["services"]["legacy_bridge_8960"]["reconciled_boot_changes"] == 1

    # Even after 14 full days with 0 further traffic, evaluate_b4_forwarding_exit MUST block due to real delta=1!
    t14 = t0 + timedelta(days=14, minutes=5)
    obs["effective_observation_seconds"] = (
        float(fb_doc["baseline_effective_observation_seconds"]) + (t14 - t0).total_seconds()
    )
    obs["last_sample_at"] = t14.isoformat()
    obs["last_sample_epoch"] = t14.timestamp()
    h["short_obs_file"].write_text(json.dumps(obs), encoding="utf-8")

    st = json.loads(h["state_file"].read_text(encoding="utf-8"))
    st["bridge_boot_id"] = "boot-real-2"
    h["state_file"].write_text(json.dumps(st), encoding="utf-8")

    with monkeypatch.context() as mp:
        mp.setenv("CURL_BIN", "")
        from unittest.mock import create_autospec

        fake_http = create_autospec(preflight._http_request, return_value=(200, _bridge_health(b2), None))
        mp.setattr(preflight, "_http_request", fake_http)
        ok_exit, rep_exit = preflight.evaluate_b4_forwarding_exit(
            repo_root=h["repo"],
            short_observation_file=h["short_obs_file"],
            min_days=14.0,
            now_dt=t14 + timedelta(seconds=30),
        )
    assert ok_exit is False
    assert rep_exit["nonzero_real_calls_delta"].get("alphaengine") == 1, rep_exit

    # Part 1B: Unreconciled restart (no previous_boot_final_counters, zero after restart) MUST fail with gap!
    obs_unrec = export_mod.update_short_observation_state(
        None,
        research_host_status=200,
        research_host_health=rh_health,
        legacy_bridge_status=200,
        legacy_bridge_health={
            "ok": True,
            "boot_id": "boot-unrec-1",
            "draining": False,
            "route_metrics": {},
            "legacy_forwarded_calls_by_route": {},
            "legacy_forwarded_ingests_by_target": {},
        },
        now=t0,
    )
    obs_unrec = export_mod.update_short_observation_state(
        obs_unrec,
        research_host_status=200,
        research_host_health=rh_health,
        legacy_bridge_status=200,
        legacy_bridge_health={
            "ok": True,
            "boot_id": "boot-unrec-2",
            "draining": False,
            "route_metrics": {},
            "legacy_forwarded_calls_by_route": {},
            "legacy_forwarded_ingests_by_target": {},
        },
        now=t0 + timedelta(minutes=2),
    )
    assert obs_unrec["services"]["legacy_bridge_8960"]["unreconciled_boot_change_count"] == 1
    obs_unrec["effective_observation_seconds"] = (t14 - t0).total_seconds()
    obs_unrec["last_sample_at"] = t14.isoformat()
    obs_unrec["last_sample_epoch"] = t14.timestamp()
    unrec_obs_file = tmp_path / "obs_unrec.json"
    unrec_obs_file.write_text(json.dumps(obs_unrec), encoding="utf-8")

    with monkeypatch.context() as mp:
        mp.setenv("CURL_BIN", "")
        live_unrec = {
            "ok": True,
            "boot_id": "boot-unrec-2",
            "draining": False,
            "legacy_forwarded_calls_by_route": {},
            "legacy_forwarded_ingests_by_target": {},
        }
        fake_http2 = create_autospec(preflight._http_request, return_value=(200, live_unrec, None))
        mp.setattr(preflight, "_http_request", fake_http2)
        ok_u, rep_u = preflight.evaluate_b4_forwarding_exit(
            repo_root=h["repo"],
            short_observation_file=unrec_obs_file,
            min_days=14.0,
            now_dt=t14 + timedelta(seconds=30),
        )
    assert ok_u is False
    assert any(g["kind"] == "unreconciled_bridge_restart" for g in rep_u["gaps"]), rep_u

    # Part 2: Same-boot live counter regression MUST be rejected
    obs_reg = json.loads(json.dumps(obs))
    obs_reg["services"]["legacy_bridge_8960"]["last_raw_counters"]["legacy_forwarded_calls_by_route"] = {
        "company-wiki": {"real": 3, "probe": 0}
    }
    obs_reg_file = tmp_path / "obs_reg.json"
    obs_reg_file.write_text(json.dumps(obs_reg), encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setenv("CURL_BIN", "")
        live_reg = _bridge_health(b2)
        live_reg["legacy_forwarded_calls_by_route"] = {"company-wiki": {"real": 1, "probe": 0}}
        fake_http_reg = create_autospec(preflight._http_request, return_value=(200, live_reg, None))
        mp.setattr(preflight, "_http_request", fake_http_reg)
        ok_reg, rep_reg = preflight.evaluate_b4_forwarding_exit(
            repo_root=h["repo"],
            short_observation_file=obs_reg_file,
            min_days=14.0,
            now_dt=t14 + timedelta(seconds=30),
        )
    assert ok_reg is False
    assert any("regressed" in e for e in rep_reg["errors"]), rep_reg

    # Part 3 (C3-6): Operation ID mismatch rejects stale baseline from prior cutover
    _set_b4_steady_state(h, snap, op_id="sw4-newer-cutover-op")
    with monkeypatch.context() as mp:
        mp.setenv("CURL_BIN", "")
        fake_http3 = create_autospec(preflight._http_request, return_value=(200, _bridge_health(b2), None))
        mp.setattr(preflight, "_http_request", fake_http3)
        ok_stale_op, rep_stale_op = preflight.evaluate_b4_forwarding_exit(
            repo_root=h["repo"],
            short_observation_file=h["short_obs_file"],
            min_days=14.0,
            now_dt=t14 + timedelta(seconds=30),
        )
    assert ok_stale_op is False
    assert any("operation_id mismatch" in e for e in rep_stale_op["errors"]), rep_stale_op

    # Part 4 (C3-6): Verifiable --reset-window preserves switch_baseline and allows subsequent clean 14d to pass
    _set_b4_steady_state(h, snap, op_id="sw4-fwd-e2e")
    with monkeypatch.context() as mp:
        mp.setenv("CURL_BIN", "")
        fake_http4 = create_autospec(preflight._http_request, return_value=(200, _bridge_health(b2), None))
        mp.setattr(preflight, "_http_request", fake_http4)
        ok_rst, payload_rst, errs_rst = preflight.record_b4_forwarding_baseline(
            repo_root=h["repo"],
            short_observation_file=h["short_obs_file"],
            reset_window=True,
            reset_reason="cleared legacy caller and restarted observation window",
        )
    assert ok_rst, errs_rst
    assert payload_rst["window_reset_count"] == 1
    assert payload_rst["switch_baseline"]["recorded_at"] == t0.isoformat()
    assert len(payload_rst["window_reset_history"]) == 1

    # Pin reset recorded_at to t14, then run a clean 14d window with a reconciled 0-traffic planned restart (b2 -> b3)
    fb_rst = json.loads(fb_path.read_text(encoding="utf-8"))
    fb_rst["recorded_at"] = t14.isoformat()
    fb_path.write_text(json.dumps(fb_rst), encoding="utf-8")

    assert b2.finalize_forwarding_metrics_shutdown() is True
    b3 = _make_min_bridge("boot-real-3")
    t28_start = t14 + timedelta(minutes=2)
    obs_clean = export_mod.update_short_observation_state(
        obs,
        research_host_status=200,
        research_host_health=rh_health,
        legacy_bridge_status=200,
        legacy_bridge_health=_bridge_health(b3),
        now=t28_start,
    )
    t28 = t14 + timedelta(days=14, minutes=5)
    obs_clean["effective_observation_seconds"] = (
        float(fb_rst["baseline_effective_observation_seconds"]) + (t28 - t14).total_seconds()
    )
    obs_clean["last_sample_at"] = t28.isoformat()
    obs_clean["last_sample_epoch"] = t28.timestamp()
    h["short_obs_file"].write_text(json.dumps(obs_clean), encoding="utf-8")

    with monkeypatch.context() as mp:
        mp.setenv("CURL_BIN", "")
        fake_http5 = create_autospec(preflight._http_request, return_value=(200, _bridge_health(b3), None))
        mp.setattr(preflight, "_http_request", fake_http5)
        ok_pass, rep_pass = preflight.evaluate_b4_forwarding_exit(
            repo_root=h["repo"],
            short_observation_file=h["short_obs_file"],
            min_days=14.0,
            now_dt=t28 + timedelta(seconds=30),
        )
    assert ok_pass is True, rep_pass
    assert rep_pass["gaps"] == [] and rep_pass["errors"] == []
    assert rep_pass["window"]["window_reset_count"] == 1


def test_branch_c_healthz_timeout_live_process_blocked_and_require_valid_receipt(tmp_path: Path) -> None:
    """Codex C3-7 & C3-11:
    1) When AlphaEngine kernel lock is free (Branch C candidate) and :8960 is still running in launchd
       but `/healthz` times out, `alphaengine-lock-holder` MUST fail with branch=ERROR so rollback never
       skips draining and never boots out a live process.
    2) `alphaengine-lock-holder --require-valid-receipt` exits non-zero when receipt is missing/invalid,
       and exits 0 when a valid matching receipt exists.
    """
    h = _build_b4_harness(tmp_path)
    snap = _create_b4_pre_snapshot(h)
    _set_b4_steady_state(h, snap, op_id="sw4-branch-c-timeout")
    # AlphaEngine kernel lock is FREE, :8960 is STILL loaded in launchd, but /healthz times out!
    h["set_ae_lock"]("none")
    st = json.loads(h["state_file"].read_text(encoding="utf-8"))
    st["ae_holder"] = "none"
    st["loaded"] = {"com.dalton.researchdata-bridge": True}
    h["state_file"].write_text(json.dumps(st), encoding="utf-8")

    env_to = {**h["env"], "FAKE_HEALTHZ_TIMEOUT_8960": "1"}
    r_alh = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "alphaengine-lock-holder",
            "--repo",
            str(h["repo"]),
            "--home",
            str(h["home"]),
            "--bridge-env",
            str(h["bridge_env"]),
            "--research-host-env",
            str(h["rh_env"]),
        ],
        env=env_to,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_alh.returncode == 1
    out_alh = json.loads(r_alh.stdout)
    assert out_alh["branch"] == "ERROR"
    assert out_alh["bridge_process_state"] == "running"

    # Rollback script MUST NOT bootout :8960 on this timeout!
    r_rb = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap), "--skip-idle-wait", "--no-db-lock"],
        env=env_to,
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    assert r_rb.returncode != 0
    st_after = json.loads(h["state_file"].read_text(encoding="utf-8"))
    assert "bootout:com.dalton.researchdata-bridge" not in st_after["events"]

    # Part 2 (C3-11): --require-valid-receipt enforces receipt_valid == true
    st2 = json.loads(h["state_file"].read_text(encoding="utf-8"))
    st2["loaded"] = {}
    h["state_file"].write_text(json.dumps(st2), encoding="utf-8")
    rcpt_path = h["ae_cache_db"].parent / ".alphaengine.handoff-receipt.json"
    rcpt_path.unlink(missing_ok=True)

    r_no_rcpt = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "alphaengine-lock-holder",
            "--repo",
            str(h["repo"]),
            "--home",
            str(h["home"]),
            "--bridge-env",
            str(h["bridge_env"]),
            "--research-host-env",
            str(h["rh_env"]),
            "--operation-id",
            "op-step5-check",
            "--require-valid-receipt",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_no_rcpt.returncode == 1
    assert json.loads(r_no_rcpt.stdout)["receipt_valid"] is False

    rcpt_path.write_text(
        json.dumps(
            {
                "operation_id": "op-step5-check",
                "holder": "legacy_bridge_8960",
                "sealed": True,
                "consumed": False,
                "wal_checkpoint_busy": 0,
                "usage_synced": True,
            }
        ),
        encoding="utf-8",
    )
    r_ok_rcpt = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "alphaengine-lock-holder",
            "--repo",
            str(h["repo"]),
            "--home",
            str(h["home"]),
            "--bridge-env",
            str(h["bridge_env"]),
            "--research-host-env",
            str(h["rh_env"]),
            "--operation-id",
            "op-step5-check",
            "--require-valid-receipt",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_ok_rcpt.returncode == 0, r_ok_rcpt.stdout + r_ok_rcpt.stderr
    assert json.loads(r_ok_rcpt.stdout)["receipt_valid"] is True


def test_preflight_batch4_zero_disk_tmp_concurrent_real_ingest_and_prepare_probe_404(
    tmp_path: Path,
) -> None:
    """Codex C3-8 & C3-9:
    1) `--batch4` under CURL_BIN passes headers in memory (`-K -`) and creates ZERO `.dalton-curl-*.cfg` temp files.
    2) Concurrent real production ingest incrementing `real` counters during preflight does NOT cause false failure.
    3) Missing controlled-probe attribution on bridge ingest preview fails preflight.
    4) Outdated bridge returning 404 on `/internal/ai-finance/prepare-probe` is blocked BEFORE downtime.
    """
    h = _build_b4_harness(tmp_path)
    # Use a read-only TMPDIR so ANY attempt to create a temp .cfg/.hdr file during --batch4 would fail immediately!
    ro_tmp = tmp_path / "ro_tmp"
    ro_tmp.mkdir()
    ro_tmp.chmod(0o500)
    try:
        # 1) + 2): Zero disk temp files + concurrent real production ingest -> MUST PASS
        r_ok = subprocess.run(
            [
                sys.executable,
                str(PREFLIGHT_PY),
                "--batch4",
                "--repo",
                str(h["repo"]),
                "--home",
                str(h["home"]),
                "--plan-file",
                str(h["plan_file"]),
                "--short-observation-file",
                str(h["short_obs_file"]),
                "--report-json",
            ],
            env={
                **h["env"],
                "TMPDIR": str(ro_tmp),
                "FAKE_BRIDGE_CONCURRENT_REAL_INGEST": "1",
            },
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr
        assert json.loads(r_ok.stdout)["ok"] is True
    finally:
        ro_tmp.chmod(0o700)

    # 3) Missing controlled-probe attribution -> MUST FAIL
    r_no_attr = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "--batch4",
            "--repo",
            str(h["repo"]),
            "--home",
            str(h["home"]),
            "--plan-file",
            str(h["plan_file"]),
            "--short-observation-file",
            str(h["short_obs_file"]),
            "--report-json",
        ],
        env={**h["env"], "FAKE_BRIDGE_INGEST_DROP_PROBE_ATTR": "1"},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_no_attr.returncode != 0
    by_attr = {c["check"]: c for c in json.loads(r_no_attr.stdout)["checks"]}
    assert by_attr["pre_cutover_ingest_preview"]["status"] == "fail"
    assert "controlled-probe attribution" in by_attr["pre_cutover_ingest_preview"]["detail"]

    # 4) C3-8: /internal/ai-finance/prepare-probe returns 404 (outdated bridge) -> MUST FAIL before downtime
    r_404 = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "--batch4",
            "--repo",
            str(h["repo"]),
            "--home",
            str(h["home"]),
            "--plan-file",
            str(h["plan_file"]),
            "--short-observation-file",
            str(h["short_obs_file"]),
            "--report-json",
        ],
        env={**h["env"], "FAKE_AI_FINANCE_PREPARE_PROBE_404": "1"},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_404.returncode != 0
    by_404 = {c["check"]: c for c in json.loads(r_404.stdout)["checks"]}
    assert by_404["pre_cutover_ingest_preview"]["status"] == "fail"
    assert "prepare-probe" in by_404["pre_cutover_ingest_preview"]["detail"]


def test_check_bridge_sh_b3b_steady_inline_comment_precedence_and_docker_ps_failure_blocks_reopen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex C3-12 & C3-13:
    1) Argument-less `check_bridge.sh` in `b3b_steady` reuses runtime dotenv parsing & precedence:
       inline comments in shared `.env` (`DALTON_BRIDGE_MCP_MODE=full # 稳态`) parse cleanly, and
       stale control keys in private `researchdata-bridge.env` do NOT override shared `.env`.
    2) When `docker ps` fails during rollback Step 5 sandbox enumeration, script keeps gate CLOSED
       and reports `5/7 list-sandboxes` instead of treating error as zero active sandboxes.
    """
    import io
    import urllib.request

    # Part 1 (C3-12): Argument-less check_bridge.sh b3b_steady with inline comment + stale private control key
    case_dir = tmp_path / "b3b_check_bridge"
    case_dir.mkdir()
    (case_dir / ".env").write_text(
        "APP_ENV=dalton\n"
        "DALTON_BATCH4_CONNECTORS_ENABLED=false # 切换前稳态\n"
        "DALTON_BRIDGE_MCP_MODE=full # 稳态\n",
        encoding="utf-8",
    )
    br_env = case_dir / "bridge.env"
    br_env.write_text(
        "DALTON_BRIDGE_HOST=127.0.0.1\n"
        "DALTON_BRIDGE_PORT=8960\n"
        "DALTON_BRIDGE_TOKEN=tok-br-b3b\n"
        "DALTON_BRIDGE_ADMIN_TOKEN=adm-br-b3b\n"
        "DALTON_BRIDGE_MCP_MODE=discord_only\n"  # Stale control key in private service file MUST be ignored!
        "DALTON_BATCH4_CONNECTORS_ENABLED=true\n",  # Stale control key in private service file MUST be ignored!
        encoding="utf-8",
    )
    rh_env = case_dir / "rh.env"
    rh_env.write_text(
        "DALTON_RESEARCH_HOST_TOKEN=tok-rh-b3b\n"
        "DALTON_RESEARCH_ADMIN_TOKEN=adm-rh-b3b\n",
        encoding="utf-8",
    )

    sh_text = CHECK_BRIDGE_SH.read_text(encoding="utf-8")
    py_code = sh_text.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]

    class _FakeResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._data = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._data

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    def _fake_urlopen(req: Any, timeout: float = 10) -> _FakeResp:
        import urllib.error as _uerr

        url = req.full_url if hasattr(req, "full_url") else str(req)
        if ":8960/healthz" in url:
            return _FakeResp({"ok": True, "server_version": "1.0", "mcp_mode": "full"})
        if ":8960/mcp/invalid-token-probe" in url:
            raise _uerr.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b"{}"))
        if ":8951/mcp/company-wiki" in url:
            return _FakeResp(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {
                                        "ok": True,
                                        "status": "ok",
                                        "_sources": [
                                            {"document_id": "wiki-1", "identity": "internal_note"}
                                        ],
                                    }
                                ),
                            }
                        ]
                    },
                }
            )
        if ":8951/mcp/guidepoint" in url:
            return _FakeResp(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {
                                        "ok": True,
                                        "status": "ok",
                                        "_sources": [
                                            {"document_id": "gp-1", "identity": "expert", "publisher": "GP"}
                                        ],
                                    }
                                ),
                            }
                        ]
                    },
                }
            )
        if ":8960/mcp" in url:
            body = json.loads(req.data.decode("utf-8"))
            m = body.get("method")
            if m == "initialize":
                return _FakeResp({"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"version": "1.0"}}})
            if m == "tools/list":
                return _FakeResp(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "tools": [
                                {"name": "catalog"},
                                {"name": "research"},
                                {"name": "finance"},
                                {"name": "news", "inputSchema": {"properties": {"route": {"enum": []}}}},
                                {"name": "community", "inputSchema": {"properties": {"route": {"enum": ["xueqiu"]}}}},
                                {"name": "macro"},
                            ]
                        },
                    }
                )
            if m == "tools/call":
                tname = body["params"]["name"]
                targs = body["params"].get("arguments") or {}
                if tname == "catalog":
                    return _FakeResp(
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "result": {
                                "content": [
                                    {
                                        "type": "text",
                                        "text": json.dumps(
                                            {"ok": True, "routes": [{"id": "alphaengine"}, {"id": "sec"}, {"id": "estimates"}]}
                                        ),
                                    }
                                ]
                            },
                        }
                    )
                if tname == "research":
                    return _FakeResp(
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "result": {
                                "content": [
                                    {
                                        "type": "text",
                                        "text": json.dumps(
                                            {
                                                "ok": True,
                                                "status": "ok",
                                                "_declared_sources": [
                                                    {"document_id": "ae-1", "identity": "broker_report", "publisher": "AE"}
                                                ],
                                            }
                                        ),
                                    }
                                ]
                            },
                        }
                    )
                if tname == "finance":
                    ident = "filing" if targs.get("route") == "sec" else "street_estimate"
                    return _FakeResp(
                        {
                            "jsonrpc": "2.0",
                            "id": 5,
                            "result": {
                                "content": [
                                    {
                                        "type": "text",
                                        "text": json.dumps(
                                            {
                                                "ok": True,
                                                "status": "ok",
                                                "_declared_sources": [{"document_id": f"{ident}-1", "identity": ident}],
                                            }
                                        ),
                                    }
                                ]
                            },
                        }
                    )
        raise AssertionError(f"unexpected url in b3b_steady check_bridge.sh: {url}")

    fake_lctl_bin = tmp_path / "fake_launchctl_bin"
    fake_lctl_bin.mkdir(exist_ok=True)
    fake_lctl = fake_lctl_bin / "launchctl"
    fake_lctl.write_text(_FAKE_LAUNCHCTL_BRIDGE_LOADED, encoding="utf-8")
    fake_lctl.chmod(0o755)
    buf = io.StringIO()
    with monkeypatch.context() as mp:
        for k in ("DALTON_BATCH4_CONNECTORS_ENABLED", "DALTON_BRIDGE_MCP_MODE", "APP_ENV", "DALTON_PROFILE"):
            mp.delenv(k, raising=False)
        mp.setenv("PATH", f"{fake_lctl_bin}:{os.environ.get('PATH', '')}")
        mp.setattr(urllib.request, "urlopen", _fake_urlopen)
        mp.setattr(sys, "stdout", buf)
        # Empty 4th arg = argument-less invocation
        mp.setattr(sys, "argv", ["check_bridge.sh", str(br_env), str(rh_env), str(case_dir), ""])
        exec(compile(py_code, str(CHECK_BRIDGE_SH), "exec"), {"__name__": "__main__"})
    assert "state=b3b_steady" in buf.getvalue()

    # Part 2 (C3-13): docker ps failure during rollback Step 5 keeps admission gate CLOSED
    h = _build_b4_harness(tmp_path / "docker_ps_fail")
    snap = _create_b4_pre_snapshot(h)
    _set_b4_steady_state(h, snap, op_id="sw4-docker-ps-fail")
    h["set_ae_lock"]("research_host_8951")
    r_ps = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap), "--skip-idle-wait", "--no-db-lock"],
        env={**h["env"], "FAKE_DOCKER_PS_FAIL": "1"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r_ps.returncode != 0
    assert "5/7 list-sandboxes" in r_ps.stderr
    assert "GATE STATE: CLOSED" in r_ps.stderr
    assert json.loads(h["adm_file"].read_text(encoding="utf-8"))["paused"] is True


# ---------------------------------------------------------------------------
# Round 5: 6 High-Severity Fixes (Codex High #1-#5 + Grok High)
# ---------------------------------------------------------------------------


def test_r5_codex_high1_step10_post_baseline_rollback_and_deploy_main_guidance(tmp_path: Path) -> None:
    """Codex High #1:
    After Step 10 writes baseline pointer (`active_batch=b4`, `pending_transition=null`,
    `rollback_snapshot_dir=<snap>`) while `handoff-journal.json` still has `switch_b4` with
    `completed=false` (e.g. `gate-set` or `gate-verify` failed in Step 10):
      1) `deploy_main.sh` cutover guard blocks with explicit guidance to either run
         `rollback_batch4_connectors.sh` OR finish Step 10 gate reopen + `journal-set completed=true`.
      2) `preflight.verify_rollback_target()` accepts this state.
      3) One-click `rollback_batch4_connectors.sh` succeeds and cleanly converges back to `b3b_steady`.
    """
    h = _build_b4_harness(tmp_path)
    snap = _create_b4_pre_snapshot(h)
    h["repo_env"].write_text(
        h["repo_env"]
        .read_text(encoding="utf-8")
        .replace("DALTON_BATCH4_CONNECTORS_ENABLED=false", "DALTON_BATCH4_CONNECTORS_ENABLED=true")
        .replace("DALTON_BRIDGE_MCP_MODE=full", "DALTON_BRIDGE_MCP_MODE=forward_migrated"),
        encoding="utf-8",
    )
    os.unlink(h["web_cur"])
    os.symlink("rel-b4", h["web_cur"])
    # Step 10 wrote baseline pointer to b4 (pending_transition=null), but gate-set/gate-verify failed
    # before journal-set completed=true, leaving gate closed and journal completed=false.
    h["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b4",
                "rollback_snapshot_dir": str(snap),
                "pending_transition": None,
            }
        ),
        encoding="utf-8",
    )
    h["journal_file"].write_text(
        json.dumps(
            {
                "operation": "switch_b4",
                "operation_id": "sw4-step10-gate-fail",
                "snapshot_dir": str(snap),
                "completed": False,
                "phase": "step10_gate_reopen",
                "target_owner": "research_host_8951",
                "alphaengine_target_owner": "research_host_8951",
            }
        ),
        encoding="utf-8",
    )
    adm = json.loads(h["adm_file"].read_text(encoding="utf-8"))
    adm["paused"] = True
    adm["pause_host_direct"] = True
    h["adm_file"].write_text(json.dumps(adm), encoding="utf-8")
    h["set_ae_lock"]("research_host_8951")
    st = json.loads(h["state_file"].read_text(encoding="utf-8"))
    st["ae_holder"] = "research_host_8951"
    st["bridge_mcp_mode"] = "forward_migrated"
    h["state_file"].write_text(json.dumps(st), encoding="utf-8")

    # 1) deploy_main.sh guard must reject and give explicit Chinese instructions for both rollback & Step 10 finish
    dm_script = DEPLOY_MAIN_SH.read_text(encoding="utf-8")
    m = re.search(r"(_check_connectors_cutover_guard\(\) \{[\s\S]*?\n\})", dm_script)
    assert m is not None
    guard_sh = tmp_path / "run_guard.sh"
    guard_sh.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        f'REPO_ROOT="{h["repo"]}"\n'
        "err() { echo \"$*\" >&2; exit 1; }\n"
        f"{m.group(1)}\n"
        "_check_connectors_cutover_guard\n",
        encoding="utf-8",
    )
    guard_sh.chmod(0o755)
    r_dm = subprocess.run(
        ["/bin/bash", str(guard_sh)],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_dm.returncode != 0
    assert "rollback_batch4_connectors.sh" in r_dm.stderr
    assert "completed=true" in r_dm.stderr

    # 2) preflight verify_rollback_target accepts this Step 10 finalizing state
    ok_vt, info_vt, errs_vt = preflight.verify_rollback_target(
        repo_root=h["repo"],
        script_name="rollback_batch4_connectors.sh",
        snapshot_dir=snap,
    )
    assert ok_vt is True, (info_vt, errs_vt)

    # 3) One-click rollback succeeds cleanly and converges to b3b_steady
    r_rb = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap), "--skip-idle-wait", "--no-db-lock"],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r_rb.returncode == 0, r_rb.stdout + r_rb.stderr
    assert "ROLLBACK_B4_OK" in r_rb.stdout
    bs_final = json.loads(h["baseline_file"].read_text(encoding="utf-8"))
    assert bs_final["active_batch"] == "b3b"
    assert bs_final["pending_transition"] is None
    assert json.loads(h["adm_file"].read_text(encoding="utf-8"))["paused"] is False


def test_r5_codex_high2_grok_high_completed_rollback_clears_migration_and_second_cutover_early_rollback_succeeds(
    tmp_path: Path,
) -> None:
    """Codex High #2 + Grok High:
    1) Completed rollback clears all 6 `automation_migration_*` fields in `handoff-journal.json` to null.
    2) Even when a prior journal retained stale `automation_migration_operation_id` + `rolled_back`,
       a second cutover interrupted right after Step 2 `baseline-set` and BEFORE Step 2 `journal-set`
       is NOT deadlocked by the stale migration fields: one-click rollback succeeds cleanly AND
       rerunning the exact same command is idempotent.
    """
    # Part A: Round 1 switch with migration -> complete rollback clears all migration fields
    h1 = _build_b4_harness(tmp_path / "round1")
    snap1 = _create_b4_pre_snapshot(h1)
    arch1 = h1["cutover_dir"] / "archive-round1.json"
    _write_valid_migration_archive(arch1, [h1["plan_file"]])
    _set_b4_steady_state(
        h1,
        snap1,
        op_id="sw4-round1",
        journal_extra={
            "automation_migration_operation_id": "sw4-round1",
            "automation_migration_plan_id": "plan-b4-001",
            "automation_migration_state": "applied",
            "automation_migration_archive": str(arch1),
            "automation_migration_receipt": str(h1["cutover_dir"] / "receipt-r1.json"),
            "automation_migration_plan_files": [str(h1["plan_file"])],
        },
    )
    h1["set_ae_lock"]("research_host_8951")
    r1 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap1), "--skip-idle-wait", "--no-db-lock"],
        env=h1["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r1.returncode == 0, r1.stdout + r1.stderr
    j1 = json.loads(h1["journal_file"].read_text(encoding="utf-8"))
    assert j1["completed"] is True
    for k in (
        "automation_migration_operation_id",
        "automation_migration_plan_id",
        "automation_migration_state",
        "automation_migration_archive",
        "automation_migration_receipt",
        "automation_migration_plan_files",
    ):
        assert j1.get(k) is None, f"expected {k} to be cleared after rollback, got {j1.get(k)!r}"

    # Part B: Simulate second cutover right after Step 2 `baseline-set` and BEFORE Step 2 `journal-set`,
    # with BOTH: (i) freshly cleared journal from Part A, AND (ii) legacy pre-Round-5 journal retaining
    # stale `automation_migration_operation_id="sw4-round1"` + `automation_migration_state="rolled_back"`.
    for label, stale_extra in (
        ("cleared_journal", {}),
        (
            "legacy_stale_rolled_back_journal",
            {
                "automation_migration_operation_id": "sw4-round1",
                "automation_migration_plan_id": "plan-b4-001",
                "automation_migration_state": "rolled_back",
                "automation_migration_archive": str(tmp_path / "deleted-old-archive.json"),
                "automation_migration_plan_files": [str(tmp_path / "deleted-old-plan.json")],
            },
        ),
    ):
        h2 = _build_b4_harness(tmp_path / label)
        snap2 = _create_b4_pre_snapshot(h2)
        # Step 2 baseline-set wrote new switch pending_transition (op sw4-round2),
        # but crashed BEFORE Step 2 journal-set, so handoff-journal still holds completed rollback_b4 from round 1!
        h2["baseline_file"].write_text(
            json.dumps(
                {
                    "active_batch": "b3b",
                    "rollback_snapshot_dir": None,
                    "pending_transition": {
                        "op": "switch",
                        "from_batch": "b3b",
                        "to_batch": "b4",
                        "snapshot_dir": str(snap2),
                        "operation_id": "sw4-round2",
                    },
                }
            ),
            encoding="utf-8",
        )
        j_prev = {
            "operation": "rollback_b4",
            "operation_id": "rb4-round1",
            "snapshot_dir": str(snap1),
            "completed": True,
            "target_owner": "legacy_bridge_8960",
            **stale_extra,
        }
        h2["journal_file"].write_text(json.dumps(j_prev), encoding="utf-8")

        # First run interrupted mid-flight at Step 1 gate-verify (after baseline-set + gate-set) ->
        # rerunning the exact same command succeeds cleanly without deadlocking on stale round1 fields!
        r2_interrupt = subprocess.run(
            ["/bin/bash", str(ROLLBACK_B4_SH), str(snap2), "--skip-idle-wait", "--no-db-lock"],
            env={**h2["env"], "FAKE_BACKEND_REJECT_GATE_VERIFY": "1"},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert r2_interrupt.returncode != 0, f"{label} interrupt should fail at gate-verify"

        # Rerun exact same original command -> succeeds and clears stale migration fields
        r2 = subprocess.run(
            ["/bin/bash", str(ROLLBACK_B4_SH), str(snap2), "--skip-idle-wait", "--no-db-lock"],
            env=h2["env"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert r2.returncode == 0, f"{label}: {r2.stdout}\n{r2.stderr}"
        assert "ROLLBACK_B4_OK" in r2.stdout
        assert not h2["migrate_log"].exists(), f"{label}: must not invoke --rollback for stale round1 migration"
        j2_done = json.loads(h2["journal_file"].read_text(encoding="utf-8"))
        assert j2_done["completed"] is True
        assert j2_done.get("automation_migration_operation_id") is None
        assert j2_done.get("automation_migration_state") is None

        # Accidental rerun after completion is cleanly rejected at Step 0 with zero state modified
        j2_snap = h2["journal_file"].read_text(encoding="utf-8")
        bs2_snap = h2["baseline_file"].read_text(encoding="utf-8")
        adm2_snap = h2["adm_file"].read_text(encoding="utf-8")
        r2_after = subprocess.run(
            ["/bin/bash", str(ROLLBACK_B4_SH), str(snap2), "--skip-idle-wait", "--no-db-lock"],
            env=h2["env"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert r2_after.returncode != 0
        assert "zero state modified" in r2_after.stderr
        assert h2["journal_file"].read_text(encoding="utf-8") == j2_snap
        assert h2["baseline_file"].read_text(encoding="utf-8") == bs2_snap
        assert h2["adm_file"].read_text(encoding="utf-8") == adm2_snap


@pytest.mark.asyncio
async def test_r5_codex_high3_unclean_restart_and_ledger_persist_failure_cannot_pass_forwarding_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex High #3:
    1) Bridge writes initial ledger (`real=0, clean_shutdown=False`), then restarts WITHOUT clean shutdown
       (simulating crash after writing ledger / before counter flush) -> MUST NOT pass `evaluate_b4_forwarding_exit`
       and MUST list the unreconciled restart gap.
    2) Real `_forward_research_host_mcp` / `_forward_research_host_ingest` when ledger persistence fails
       refuses forwarding (`forwarding_metrics_persist_failed`) without contacting `:8951`, marks
       `forwarding_metrics_persisted=False`, and `evaluate_b4_forwarding_exit` fails closed with gap listed.
    3) Real `_forward_research_host_mcp` crashes AFTER contacting `:8951` and BEFORE response returns:
       write-ahead ALREADY persisted `real=1` + `clean_shutdown=False` -> restart catches BOTH `real=1`
       AND `unreconciled_bridge_restart`!
    """
    from datetime import datetime, timedelta, timezone
    from unittest.mock import create_autospec

    bridge_mod = _load_module("dalton_bridge_r5_h3", REPO_ROOT / "scripts" / "dalton" / "researchdata_bridge.py")
    export_mod = _load_module("dalton_export_ops_r5_h3", PROD_OPS / "export_ops_status.py")

    ledger_path = tmp_path / "legacy_forwarding_metrics.json"
    monkeypatch.setenv("DALTON_BRIDGE_FORWARDING_METRICS_FILE", str(ledger_path))

    def _make_bridge(boot_id: str) -> Any:
        b = bridge_mod.ResearchDataBridge.__new__(bridge_mod.ResearchDataBridge)
        b.cfg = type("Cfg", (), {"cache_dir": tmp_path, "wiki_ingest_timeout_s": 10.0})()
        b.boot_id = boot_id
        b._route_metrics = {}
        b._legacy_forwarded_calls_by_route = {}
        b._legacy_forwarded_ingests_by_target = {}
        b._forwarding_metrics_lock = __import__("threading").Lock()
        b._forwarding_metrics_persisted = False
        b._forwarding_ledger_dirty = False
        b._forwarding_clean_shutdown = False
        b._previous_boot_id = None
        b._previous_boot_final_counters = None
        b._cumulative_forwarded_calls_by_route = {}
        b._cumulative_forwarded_ingests_by_target = {}
        b._ingest_inflight = 0
        b._init_forwarding_metrics_ledger()
        return b

    def _bridge_health(b: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "boot_id": b.boot_id,
            "previous_boot_id": b._previous_boot_id,
            "forwarding_metrics_persisted": b._forwarding_metrics_persisted,
            "previous_boot_final_counters": b.previous_boot_final_counters_snapshot(),
            "forwarding_counters_cumulative": b.cumulative_forwarding_counters_snapshot(),
            "draining": False,
            "route_metrics": {},
            "legacy_forwarded_calls_by_route": b.legacy_forwarded_calls_snapshot(),
            "legacy_forwarded_ingests_by_target": b.legacy_forwarded_ingests_snapshot(),
        }

    rh_health = {
        "ok": True,
        "boot_id": "rh-r5-1",
        "draining": False,
        "connector_metrics": {},
        "ingest_metrics": {},
    }

    t0 = datetime(2026, 11, 29, 0, 0, 0, tzinfo=timezone.utc)
    h = _build_b4_harness(tmp_path / "harness")
    snap = _create_b4_pre_snapshot(h)
    _set_b4_steady_state(h, snap, op_id="sw4-r5-h3")

    # --- Case 1: Initial ledger written (real=0, clean_shutdown=False), then abrupt restart before flush ---
    b1 = _make_bridge("boot-crash-1")
    obs = export_mod.update_short_observation_state(
        None,
        research_host_status=200,
        research_host_health=rh_health,
        legacy_bridge_status=200,
        legacy_bridge_health=_bridge_health(b1),
        now=t0 - timedelta(minutes=1),
    )
    obs = export_mod.update_short_observation_state(
        obs,
        research_host_status=200,
        research_host_health=rh_health,
        legacy_bridge_status=200,
        legacy_bridge_health=_bridge_health(b1),
        now=t0,
    )
    h["short_obs_file"].write_text(json.dumps(obs), encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setenv("CURL_BIN", "")
        fake_http = create_autospec(preflight._http_request, return_value=(200, _bridge_health(b1), None))
        mp.setattr(preflight, "_http_request", fake_http)
        ok_rec, _, errs_rec = preflight.record_b4_forwarding_baseline(
            repo_root=h["repo"],
            short_observation_file=h["short_obs_file"],
            bridge_url="http://127.0.0.1:8960",
        )
    assert ok_rec, errs_rec
    fb_path = h["repo"] / preflight.DEFAULT_B4_FORWARDING_BASELINE_REL_PATH
    fb_doc = json.loads(fb_path.read_text(encoding="utf-8"))
    fb_doc["recorded_at"] = t0.isoformat()
    fb_doc["switch_baseline"]["recorded_at"] = t0.isoformat()
    fb_path.write_text(json.dumps(fb_doc), encoding="utf-8")

    # b1 crashes WITHOUT calling finalize_forwarding_metrics_shutdown(); b2 boots reading clean_shutdown=False
    b2 = _make_bridge("boot-crash-2")
    assert b2.previous_boot_final_counters_snapshot()["clean_shutdown"] is False
    obs_after_crash = export_mod.update_short_observation_state(
        obs,
        research_host_status=200,
        research_host_health=rh_health,
        legacy_bridge_status=200,
        legacy_bridge_health=_bridge_health(b2),
        now=t0 + timedelta(minutes=2),
    )
    lb_svc = obs_after_crash["services"]["legacy_bridge_8960"]
    assert lb_svc["reconciled_boot_changes"] == 0
    assert lb_svc["unreconciled_boot_change_count"] == 1
    assert lb_svc["unreconciled_boot_changes"][-1]["reason"] == "unclean_bridge_shutdown_cannot_prove_zero"

    t14 = t0 + timedelta(days=14, minutes=5)
    obs_after_crash["effective_observation_seconds"] = (
        float(fb_doc["baseline_effective_observation_seconds"]) + (t14 - t0).total_seconds()
    )
    obs_after_crash["last_sample_at"] = t14.isoformat()
    obs_after_crash["last_sample_epoch"] = t14.timestamp()
    h["short_obs_file"].write_text(json.dumps(obs_after_crash), encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setenv("CURL_BIN", "")
        fake_http2 = create_autospec(preflight._http_request, return_value=(200, _bridge_health(b2), None))
        mp.setattr(preflight, "_http_request", fake_http2)
        ok_exit, rep_exit = preflight.evaluate_b4_forwarding_exit(
            repo_root=h["repo"],
            short_observation_file=h["short_obs_file"],
            min_days=14.0,
            now_dt=t14 + timedelta(seconds=30),
        )
    assert ok_exit is False
    assert any(
        g["kind"] == "unreconciled_bridge_restart" and "unclean_bridge_shutdown_cannot_prove_zero" in g["reason"]
        for g in rep_exit["gaps"]
    ), rep_exit

    # --- Case 2: Write-ahead persistence fails on real forwarding -> refused BEFORE upstream POST & flagged ---
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "tok-host")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "tok-admin")
    unwritable_ledger = tmp_path / "not_a_dir" / "ledger.json"
    (tmp_path / "not_a_dir").write_text("file-blocking-mkdir", encoding="utf-8")
    monkeypatch.setenv("DALTON_BRIDGE_FORWARDING_METRICS_FILE", str(unwritable_ledger))

    post_spy = create_autospec(b2._post_research_host_json)
    monkeypatch.setattr(b2, "_post_research_host_json", post_spy)

    mcp_reply = await b2._forward_research_host_mcp(
        req_id=11,
        route="alphaengine",
        operation="search_library",
        call_args={"query": "NVDA"},
        eff_timeout=10,
        remaining_budget_s=10.0,
        raw_caller_token=None,
        corr_id="corr-persist-fail",
        is_controlled_probe=False,
    )
    assert post_spy.await_count == 0, "must not forward real MCP call when ledger persistence fails"
    assert b2._forwarding_metrics_persisted is False
    assert "forwarding_metrics_persist_failed" in json.dumps(mcp_reply)

    ing_code, ing_body = await b2._forward_research_host_ingest(
        "wiki",
        {"target_type": "company", "target": "nvda", "content": "note"},
        is_controlled_probe=False,
    )
    assert post_spy.await_count == 0, "must not forward real ingest when ledger persistence fails"
    assert ing_code == 503 and ing_body["error_code"] == "forwarding_metrics_persist_failed"

    # --- Case 3: Crash AFTER write-ahead persists real=1 and BEFORE upstream response returns ---
    ledger_case3 = tmp_path / "ledger_case3.json"
    monkeypatch.setenv("DALTON_BRIDGE_FORWARDING_METRICS_FILE", str(ledger_case3))
    b3 = _make_bridge("boot-midcrash-1")

    async def _crash_mid_post(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("simulated SIGKILL mid-request")

    crash_post = create_autospec(b3._post_research_host_json, side_effect=_crash_mid_post)
    monkeypatch.setattr(b3, "_post_research_host_json", crash_post)
    with pytest.raises(RuntimeError, match="simulated SIGKILL"):
        await b3._forward_research_host_mcp(
            req_id=12,
            route="alphaengine",
            operation="search_library",
            call_args={"query": "AAPL"},
            eff_timeout=10,
            remaining_budget_s=10.0,
            raw_caller_token=None,
            corr_id="corr-mid-crash",
            is_controlled_probe=False,
        )
    # Restart into b4 -> write-ahead ALREADY persisted real=1 AND clean_shutdown=False!
    b4 = _make_bridge("boot-midcrash-2")
    prev_snap = b4.previous_boot_final_counters_snapshot()
    assert prev_snap is not None
    assert prev_snap["boot_id"] == "boot-midcrash-1"
    assert prev_snap["clean_shutdown"] is False
    assert prev_snap["legacy_forwarded_calls_by_route"]["alphaengine"]["real"] == 1


def test_r5_codex_high4_unbound_archive_rejected_pre_mutation_and_step6_to_step7_resume_skips_teardown(
    tmp_path: Path,
) -> None:
    """Codex High #4:
    1) Passing explicit `--archive` when `handoff-journal.json` recorded NO migration for the current
       operation is rejected BEFORE modifying journal, pointer, or gate (zero state mutation).
    2) After rollback completes Step 6 (`phase=probes_verified_ready_for_baseline`, `b3b_probes_verified=true`)
       and fails at Step 7 `baseline-set`, rerunning the original command re-verifies live `b3b_steady`
       and jumps directly to Step 7 WITHOUT repeating `bootout` or `docker compose up`.
    """
    # Part 1: Explicit --archive with no migration recorded -> rejected pre-mutation!
    h1 = _build_b4_harness(tmp_path / "unbound_archive")
    snap1 = _create_b4_pre_snapshot(h1)
    _set_b4_steady_state(h1, snap1, op_id="sw4-no-mig")
    h1["set_ae_lock"]("research_host_8951")
    rogue_arch = h1["cutover_dir"] / "old-round-archive.json"
    _write_valid_migration_archive(rogue_arch, [h1["plan_file"]])

    before_baseline = h1["baseline_file"].read_text(encoding="utf-8")
    before_journal = h1["journal_file"].read_text(encoding="utf-8")
    before_adm = h1["adm_file"].read_text(encoding="utf-8")

    r_reject = subprocess.run(
        [
            "/bin/bash",
            str(ROLLBACK_B4_SH),
            str(snap1),
            "--archive",
            str(rogue_arch),
            "--plan-file",
            str(h1["plan_file"]),
            "--skip-idle-wait",
            "--no-db-lock",
        ],
        env=h1["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r_reject.returncode != 0
    assert "0/7 verify-migration-archive-binding" in r_reject.stderr
    assert "REJECTED BEFORE STATE CHANGE" in r_reject.stderr
    assert h1["baseline_file"].read_text(encoding="utf-8") == before_baseline
    assert h1["journal_file"].read_text(encoding="utf-8") == before_journal
    assert h1["adm_file"].read_text(encoding="utf-8") == before_adm

    # Part 2: Step 6 already verified (`b3b_probes_verified=true`), Step 7 `baseline-set` failed earlier ->
    # rerun converges directly to Step 7 WITHOUT repeating bootout / docker compose up!
    h2 = _build_b4_harness(tmp_path / "step6_resume")
    snap2 = _create_b4_pre_snapshot(h2)
    h2["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b4",
                "rollback_snapshot_dir": str(snap2),
                "pending_transition": {
                    "op": "rollback",
                    "from_batch": "b4",
                    "to_batch": "b3b",
                    "snapshot_dir": str(snap2),
                    "operation_id": "rb4-step6-done",
                },
            }
        ),
        encoding="utf-8",
    )
    h2["journal_file"].write_text(
        json.dumps(
            {
                "operation": "rollback_b4",
                "operation_id": "rb4-step6-done",
                "snapshot_dir": str(snap2),
                "phase": "probes_verified_ready_for_baseline",
                "b3b_probes_verified": True,
                "completed": False,
                "target_owner": "legacy_bridge_8960",
                "alphaengine_target_owner": "legacy_bridge_8960",
            }
        ),
        encoding="utf-8",
    )
    adm2 = json.loads(h2["adm_file"].read_text(encoding="utf-8"))
    adm2["paused"] = True
    adm2["pause_host_direct"] = True
    h2["adm_file"].write_text(json.dumps(adm2), encoding="utf-8")

    r_res = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap2), "--skip-idle-wait", "--no-db-lock"],
        env=h2["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r_res.returncode == 0, r_res.stdout + r_res.stderr
    assert "ROLLBACK_B4_OK" in r_res.stdout
    assert "b3b_probes_verified=true" in r_res.stdout
    st2 = json.loads(h2["state_file"].read_text(encoding="utf-8"))
    assert "bootout:com.dalton.research-host" not in st2["events"]
    assert "bootout:com.dalton.researchdata-bridge" not in st2["events"]
    assert not any(ev.startswith("docker_compose_up") for ev in st2["events"]), st2["events"]
    assert json.loads(h2["baseline_file"].read_text(encoding="utf-8"))["active_batch"] == "b3b"
    assert json.loads(h2["journal_file"].read_text(encoding="utf-8")).get("b3b_probes_verified") is None


@pytest.mark.asyncio
async def test_r5_codex_high5_batch4_probes_zero_server_side_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex High #5:
    Controlled `--batch4` probes must be strictly read-only with ZERO server-side writes:
      1) `ResearchDataBridge` controlled-probe forwarding (`is_controlled_probe=True`) increments
         in-memory probe counters ONLY and does NOT touch `legacy_forwarding_metrics.json`.
      2) `OpenWikiStore._ingest_sync(dry_run=True)` and `MarketDigestPartitionStore._ingest_sales_note_sync(dry_run=True)`
         create ZERO SQLite files / directories when absent, and leave existing DB files byte-for-byte
         and mtime-untouched when present.
    """
    from unittest.mock import create_autospec
    import httpx
    from src.dalton.research_host.wiki_store import OpenWikiStore

    bridge_mod = _load_module("dalton_bridge_r5_h5", REPO_ROOT / "scripts" / "dalton" / "researchdata_bridge.py")
    runtime_dir = REPO_ROOT / "scripts" / "dalton" / "research_runtime"
    if str(runtime_dir) not in sys.path:
        sys.path.insert(0, str(runtime_dir))
    from host_connectors.library_connectors import MarketDigestPartitionStore

    # Part 1: Bridge controlled probe forwarding must NOT write legacy_forwarding_metrics.json
    ledger_path = tmp_path / "probe_ro_ledger.json"
    monkeypatch.setenv("DALTON_BRIDGE_FORWARDING_METRICS_FILE", str(ledger_path))
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "tok-host")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "tok-admin")

    b = bridge_mod.ResearchDataBridge.__new__(bridge_mod.ResearchDataBridge)
    b.cfg = type("Cfg", (), {"cache_dir": tmp_path, "wiki_ingest_timeout_s": 10.0})()
    b.boot_id = "boot-probe-ro"
    b._route_metrics = {}
    b._legacy_forwarded_calls_by_route = {}
    b._legacy_forwarded_ingests_by_target = {}
    b._forwarding_metrics_lock = __import__("threading").Lock()
    b._forwarding_metrics_persisted = False
    b._forwarding_ledger_dirty = False
    b._forwarding_clean_shutdown = False
    b._previous_boot_id = None
    b._previous_boot_final_counters = None
    b._cumulative_forwarded_calls_by_route = {}
    b._cumulative_forwarded_ingests_by_target = {}
    b._ingest_inflight = 0
    b._init_forwarding_metrics_ledger()
    assert ledger_path.is_file()
    before_bytes = ledger_path.read_bytes()
    before_mtime_ns = ledger_path.stat().st_mtime_ns

    mcp_resp = create_autospec(httpx.Response, instance=True)
    mcp_resp.status_code = 200
    mcp_resp.json.return_value = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"content": [{"type": "text", "text": json.dumps({"ok": True, "items": []})}]},
    }
    ing_resp = create_autospec(httpx.Response, instance=True)
    ing_resp.status_code = 200
    ing_resp.json.return_value = {"ok": True, "status": "preview", "dry_run": True}

    post_double = create_autospec(b._post_research_host_json, side_effect=[mcp_resp, ing_resp])
    monkeypatch.setattr(b, "_post_research_host_json", post_double)

    await b._forward_research_host_mcp(
        req_id=1,
        route="alphaengine",
        operation="search_library",
        call_args={"query": "probe"},
        eff_timeout=10,
        remaining_budget_s=10.0,
        raw_caller_token=None,
        corr_id="corr-probe-ro",
        is_controlled_probe=True,
    )
    code_ing, body_ing = await b._forward_research_host_ingest(
        "wiki",
        {"target_type": "company", "target": "nvda", "content": "probe", "dry_run": True},
        is_controlled_probe=True,
    )
    assert code_ing == 200 and body_ing.get("controlled_probe") is True
    assert b.legacy_forwarded_calls_snapshot()["alphaengine"]["probe"] == 1
    assert b.legacy_forwarded_calls_snapshot()["alphaengine"]["real"] == 0
    assert b.legacy_forwarded_ingests_snapshot()["wiki"]["probe"] == 1
    assert b.legacy_forwarded_ingests_snapshot()["wiki"]["real"] == 0
    assert ledger_path.read_bytes() == before_bytes
    assert ledger_path.stat().st_mtime_ns == before_mtime_ns

    # Part 2: OpenWikiStore dry_run=True creates ZERO files when empty AND touches ZERO bytes when DB exists
    empty_wiki_root = tmp_path / "empty_wiki_root"
    wiki_store_empty = OpenWikiStore(data_root=empty_wiki_root)
    w_code, w_body = wiki_store_empty._ingest_sync(
        {
            "target_type": "company",
            "target": "NVDA",
            "content_type": "note",
            "content": "Controlled batch4 probe dry run text.",
            "date": "2026-11-30",
            "dry_run": True,
        }
    )
    assert w_code == 200 and w_body["status"] == "preview" and w_body["dry_run"] is True
    assert not empty_wiki_root.exists(), "wiki dry_run must not create data_root or wiki.db"

    existing_wiki_root = tmp_path / "existing_wiki_root"
    wiki_store_existing = OpenWikiStore(data_root=existing_wiki_root)
    wiki_store_existing.ensure_schema()
    wiki_db_before_bytes = wiki_store_existing.wiki_db.read_bytes()
    wiki_db_before_mtime = wiki_store_existing.wiki_db.stat().st_mtime_ns
    wiki_files_before = sorted(p.relative_to(existing_wiki_root).as_posix() for p in existing_wiki_root.rglob("*"))

    w_code2, w_body2 = wiki_store_existing._ingest_sync(
        {
            "target_type": "company",
            "target": "NVDA",
            "content_type": "note",
            "content": "Controlled batch4 probe dry run text 2.",
            "date": "2026-11-30",
            "dry_run": True,
        }
    )
    assert w_code2 == 200 and w_body2["status"] == "preview"
    assert wiki_store_existing.wiki_db.read_bytes() == wiki_db_before_bytes
    assert wiki_store_existing.wiki_db.stat().st_mtime_ns == wiki_db_before_mtime
    assert sorted(p.relative_to(existing_wiki_root).as_posix() for p in existing_wiki_root.rglob("*")) == wiki_files_before

    # Part 3: MarketDigestPartitionStore dry_run=True creates ZERO files when empty AND touches ZERO bytes when DB exists
    empty_md_root = tmp_path / "empty_md_root"
    md_store_empty = MarketDigestPartitionStore(data_root=empty_md_root, code_root=runtime_dir)
    s_code, s_body = md_store_empty._ingest_sales_note_sync(
        {
            "institution": "ProbeBroker",
            "title": "Batch4 dry-run probe",
            "content": "Controlled batch4 sales-notes dry-run probe content.",
            "date": "2026-11-30",
            "dry_run": True,
        }
    )
    assert s_code == 200 and s_body["status"] == "preview" and s_body["dry_run"] is True
    assert not empty_md_root.exists(), "sales-notes dry_run must not create data_root or mail.db"

    existing_md_root = tmp_path / "existing_md_root"
    md_store_existing = MarketDigestPartitionStore(data_root=existing_md_root, code_root=runtime_dir)
    md_store_existing.ensure_schema()
    mail_db_before_bytes = md_store_existing.mail_db.read_bytes()
    mail_db_before_mtime = md_store_existing.mail_db.stat().st_mtime_ns
    md_files_before = sorted(p.relative_to(existing_md_root).as_posix() for p in existing_md_root.rglob("*"))

    s_code2, s_body2 = md_store_existing._ingest_sales_note_sync(
        {
            "institution": "ProbeBroker",
            "title": "Batch4 dry-run probe 2",
            "content": "Controlled batch4 sales-notes dry-run probe content 2.",
            "date": "2026-11-30",
            "dry_run": True,
        }
    )
    assert s_code2 == 200 and s_body2["status"] == "preview"
    assert md_store_existing.mail_db.read_bytes() == mail_db_before_bytes
    assert md_store_existing.mail_db.stat().st_mtime_ns == mail_db_before_mtime
    assert sorted(p.relative_to(existing_md_root).as_posix() for p in existing_md_root.rglob("*")) == md_files_before


# ---------------------------------------------------------------------------
# Round 6: Codex High #1-#3 + Grok High
# ---------------------------------------------------------------------------


def test_r6_codex_high1_second_cutover_after_rollback_step6_migration_rollback_succeeds(
    tmp_path: Path,
) -> None:
    """Codex R5 High #1:
    Full cycle: Round 1 switch + rollback completes (leaving `previous_operation_id` on completed
    `rollback_b4` journal) -> Round 2 starts new `switch_b4` and completes Step 6 migration ->
    one-click rollback MUST build its chain from Round 2's `switch_b4.operation_id` (never inherit
    Round 1's `previous_operation_id`) and succeed. Also verifies resilience if a legacy Round 2
    `switch_b4` journal already contains a stale `previous_operation_id` from Round 1.
    """
    mig_mod = _load_module("dalton_migrate_b4_r6_h1", MIGRATE_B4_PY)

    # Part A: Real Round 1 rollback -> real preflight.py journal-set for Round 2 -> Step 6 -> Round 2 rollback
    h = _build_b4_harness(tmp_path / "full_two_rounds")
    snap1 = _create_b4_pre_snapshot(h)
    _set_b4_steady_state(h, snap1, op_id="sw4-round1-full")
    h["set_ae_lock"]("research_host_8951")
    r_rb1 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap1), "--skip-idle-wait", "--no-db-lock"],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r_rb1.returncode == 0, r_rb1.stdout + r_rb1.stderr
    j_after_rb1 = json.loads(h["journal_file"].read_text(encoding="utf-8"))
    assert j_after_rb1["operation"] == "rollback_b4"
    assert j_after_rb1["completed"] is True
    assert j_after_rb1["previous_operation_id"] == "sw4-round1-full"

    # Now start Round 2 switch_b4 via real `preflight.py journal-set` -> MUST clear stale previous_operation_id!
    snap2 = _create_b4_pre_snapshot(h)
    r_jset = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "journal-set",
            "--repo",
            str(h["repo"]),
            "operation=switch_b4",
            "operation_id=sw4-round2-full",
            f"snapshot_dir={snap2}",
            "completed=false",
            "phase=step2_intent",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_jset.returncode == 0, r_jset.stdout + r_jset.stderr
    j_r2 = json.loads(h["journal_file"].read_text(encoding="utf-8"))
    assert j_r2.get("previous_operation_id") is None

    # Register Round 2 Step 6 migration and enter switch pending / post-Step-6 state
    plan_obj = json.loads(h["plan_file"].read_text(encoding="utf-8"))
    plan_sha = mig_mod.compute_plan_sha256(plan_obj)
    arch2 = h["cutover_dir"] / "archive-round2.json"
    _write_valid_migration_archive(arch2, [h["plan_file"]])
    h["baseline_file"].write_text(
        json.dumps(
            {
                "active_batch": "b3b",
                "rollback_snapshot_dir": None,
                "pending_transition": {
                    "op": "switch",
                    "from_batch": "b3b",
                    "to_batch": "b4",
                    "snapshot_dir": str(snap2),
                    "operation_id": "sw4-round2-full",
                },
            }
        ),
        encoding="utf-8",
    )
    r_jset_mig = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "journal-set",
            "--repo",
            str(h["repo"]),
            "automation_migration_operation_id=sw4-round2-full",
            "automation_migration_state=applied",
            f"automation_migration_plan_id={plan_obj['plan_id']}",
            f"automation_migration_plan_sha256={plan_sha}",
            f"automation_migration_archive={arch2}",
            f"automation_migration_plan_files={h['plan_file']}",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_jset_mig.returncode == 0, r_jset_mig.stdout + r_jset_mig.stderr

    r_rb2 = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap2), "--skip-idle-wait", "--no-db-lock"],
        env=h["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r_rb2.returncode == 0, r_rb2.stdout + r_rb2.stderr
    assert "ROLLBACK_B4_OK" in r_rb2.stdout
    assert json.loads(h["migrate_log"].read_text(encoding="utf-8"))[:3] == ["--rollback", "--archive", str(arch2)]
    j_after_rb2 = json.loads(h["journal_file"].read_text(encoding="utf-8"))
    assert j_after_rb2["previous_operation_id"] == "sw4-round2-full"
    assert j_after_rb2["completed"] is True

    # Part B: Even if a legacy journal ALREADY had stale previous_operation_id="sw4-round1-stale"
    # alongside Round 2's switch_b4 + Step 6 migration, rollback MUST ignore the stale previous_operation_id!
    h2 = _build_b4_harness(tmp_path / "stale_prev_id_on_switch")
    snap_s = _create_b4_pre_snapshot(h2)
    arch_s = h2["cutover_dir"] / "archive-stale-prev.json"
    _write_valid_migration_archive(arch_s, [h2["plan_file"]])
    _set_b4_steady_state(
        h2,
        snap_s,
        op_id="sw4-round2-stale",
        journal_extra={
            "previous_operation_id": "sw4-round1-stale",
            "automation_migration_operation_id": "sw4-round2-stale",
            "automation_migration_state": "applied",
            "automation_migration_plan_id": "plan-b4-001",
            "automation_migration_archive": str(arch_s),
            "automation_migration_plan_files": [str(h2["plan_file"])],
        },
    )
    h2["set_ae_lock"]("research_host_8951")
    r_rb_s = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap_s), "--skip-idle-wait", "--no-db-lock"],
        env=h2["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r_rb_s.returncode == 0, r_rb_s.stdout + r_rb_s.stderr
    assert "ROLLBACK_B4_OK" in r_rb_s.stdout
    j_s_done = json.loads(h2["journal_file"].read_text(encoding="utf-8"))
    assert j_s_done["previous_operation_id"] == "sw4-round2-stale"


@pytest.mark.asyncio
async def test_r6_codex_high2_alphaengine_readonly_auth_status_zero_writes_on_token_update_and_expiring_account(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R5 High #2:
    1) Real `alphaengine-mcp/server.mjs` `authStatus({ read_only: true }, mgr)` performs ZERO writes
       (no keychain.save, no account state file write, no alert marker files, no expiry alerts) in BOTH:
       - Scenario A: desktop token updated with newer `exp` than keychain/state file;
       - Scenario B: account expiring inside alert window with no prior alert today.
    2) Real `ResearchDataBridge.handle_ai_finance_prepare_probe()` sends `auth_status` with
       `{"read_only": True}` and writes ZERO files (`alphaengine_usage.jsonl` untouched/absent).
    """
    import shutil
    from unittest.mock import create_autospec

    node_bin = shutil.which("node")
    assert node_bin, "node binary required to verify alphaengine-mcp/server.mjs read_only auth_status"

    server_mjs = (
        REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "scripts" / "alphaengine-mcp" / "server.mjs"
    )
    state_dir = tmp_path / "ae_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    node_script = tmp_path / "verify_readonly_auth_status.mjs"
    node_script.write_text(
        f"""
import assert from "node:assert/strict";
import {{ existsSync, readdirSync, writeFileSync, readFileSync }} from "node:fs";
import path from "node:path";
import {{ createAccountManager, authStatus }} from {json.dumps(server_mjs.as_uri())};

const baseDir = {json.dumps(str(state_dir))};
const nowSec = Math.floor(Date.now() / 1000);

// Scenario A: Desktop token has NEWER exp than keychain & state file -> read_only must NOT write keychain or stateFile
const stateFileA = path.join(baseDir, "state_a.json");
const kcSavesA = [];
const alertsA = [];
const mgrA = createAccountManager({{
  stateFile: stateFileA,
  nowMs: () => nowSec * 1000,
  readDesktopSnapshot: () => ({{
    appRunning: true,
    candidates: [{{
      userId: "u-updated",
      nickname: "UpdatedUser",
      phoneLast4: "1234",
      token: "tok-new-desktop",
      exp: nowSec + 86400 * 10,
    }}],
  }}),
  keychain: {{
    load: () => ({{
      userId: "u-updated",
      nickname: "UpdatedUser",
      phoneLast4: "1234",
      token: "tok-old-kc",
      exp: nowSec + 3600,
    }}),
    save: (...args) => {{ kcSavesA.push(args); return true; }},
    remove: () => true,
  }},
  sendAlert: async (...args) => {{ alertsA.push(args); return true; }},
}});
const resA = await authStatus({{ read_only: true }}, mgrA);
assert.equal(resA.status, "ready");
assert.equal(resA.authenticated, true);
assert.equal(resA.read_only, true);
assert.equal(kcSavesA.length, 0, "read_only auth_status must not save updated token to keychain");
assert.equal(existsSync(stateFileA), false, "read_only auth_status must not create stateFile");
assert.equal(alertsA.length, 0, "read_only auth_status must not send alerts");

// Scenario B: Account expiring within alert window & no alert sent today -> read_only must NOT create markers or alert
const stateFileB = path.join(baseDir, "state_b.json");
const initialStateB = JSON.stringify({{
  version: 2,
  last_used_user_id: "u-expiring",
  accounts: {{
    "u-expiring": {{
      user_id: "u-expiring",
      nickname: "ExpiringUser",
      phone_last4: "5678",
      exp: nowSec + 3600,
      quota: {{ search: {{ exhausted_at: null }}, read: {{ exhausted_at: null }} }},
      last_expiry_alert_date: null,
      updated_at: new Date(nowSec * 1000).toISOString(),
    }},
  }},
}}, null, 2) + "\\n";
writeFileSync(stateFileB, initialStateB, "utf8");
const kcSavesB = [];
const alertsB = [];
const mgrB = createAccountManager({{
  stateFile: stateFileB,
  nowMs: () => nowSec * 1000,
  readDesktopSnapshot: () => ({{ appRunning: false, candidates: [] }}),
  keychain: {{
    load: (uid) => uid === "u-expiring" ? ({{
      userId: "u-expiring",
      nickname: "ExpiringUser",
      phoneLast4: "5678",
      token: "tok-expiring",
      exp: nowSec + 3600,
    }}) : null,
    save: (...args) => {{ kcSavesB.push(args); return true; }},
    remove: () => true,
  }},
  sendAlert: async (...args) => {{ alertsB.push(args); return true; }},
}});
const resB = await authStatus({{ read_only: true }}, mgrB);
await new Promise((r) => setTimeout(r, 50));
assert.equal(resB.status, "ready");
assert.equal(resB.authenticated, true);
assert.equal(resB.read_only, true);
assert.equal(kcSavesB.length, 0);
assert.equal(alertsB.length, 0, "read_only auth_status must not fire expiring-account alert");
assert.equal(readFileSync(stateFileB, "utf8"), initialStateB, "stateFileB must remain byte-unchanged");
assert.equal(existsSync(path.join(baseDir, "alphaengine_alert_markers")), false, "alert markers dir must not be created");
assert.deepEqual(readdirSync(baseDir).sort(), ["state_b.json"]);
console.log("READONLY_AUTH_STATUS_OK");
""",
        encoding="utf-8",
    )
    r_node = subprocess.run(
        [node_bin, str(node_script)],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r_node.returncode == 0, r_node.stdout + r_node.stderr
    assert "READONLY_AUTH_STATUS_OK" in r_node.stdout

    # Part 2: Python bridge handle_ai_finance_prepare_probe passes read_only=True & skips alphaengine_usage.jsonl
    bridge_mod = _load_module("dalton_bridge_r6_h2", REPO_ROOT / "scripts" / "dalton" / "researchdata_bridge.py")
    cfg_file = tmp_path / "ai_finance_cfg.yaml"
    cfg_file.write_text("owner_user_id: user-1\n", encoding="utf-8")
    usage_jsonl = tmp_path / "alphaengine_usage.jsonl"

    b = bridge_mod.ResearchDataBridge.__new__(bridge_mod.ResearchDataBridge)
    b.cfg = type(
        "Cfg",
        (),
        {
            "ai_finance_config": cfg_file,
            "alphaengine_usage_file": usage_jsonl,
            "cache_dir": tmp_path,
        },
    )()

    seen_calls: list[tuple[str, dict[str, Any], float]] = []

    def _fake_transport(tool: str, arguments: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
        seen_calls.append((tool, dict(arguments), timeout))
        return {"status": "ready", "authenticated": True, "read_only": True}

    fake_access = type(
        "FakeAccess",
        (),
        {
            "configured_owner_user_id": staticmethod(lambda: "user-1"),
            "load_operator_config": staticmethod(lambda _p: {"ok": True}),
        },
    )()
    monkeypatch.setattr(bridge_mod, "_ai_finance_access", lambda: fake_access)
    monkeypatch.setattr(b, "_resolve_cutover_state", lambda: "b3b_steady")
    monkeypatch.setattr(
        bridge_mod,
        "_ai_finance_transport",
        create_autospec(bridge_mod._ai_finance_transport, return_value=_fake_transport),
    )

    status_code, payload = await b.handle_ai_finance_prepare_probe({})
    assert status_code == 200 and payload["ok"] is True
    assert seen_calls == [("auth_status", {"read_only": True}, 15.0)]
    # Also verify _record_alphaengine_usage skips read_only auth_status completely
    await b._record_alphaengine_usage(
        operation="auth_status",
        arguments={"route": "alphaengine", "operation": "auth_status", "params": {"read_only": True}},
        ok=True,
        error_category=None,
        count=0,
        caller={"user": "user-1"},
    )
    assert not usage_jsonl.exists(), "read_only auth_status probe must not write alphaengine_usage.jsonl"


def test_r6_codex_high3_missing_archive_pending_rejects_wrong_plan_and_all_skip_plan_pre_mutation(
    tmp_path: Path,
) -> None:
    """Codex R5 High #3:
    When `automation_migration_state=pending` and archive + zero-update receipt are absent:
      1) Passing a DIFFERENT `--plan-file` (wrong path / wrong plan_id) is rejected BEFORE running
         `--verify-unapplied`, BEFORE mutating journal/pointer/gate, and prints which plan file to pass.
      2) Replacing the plan file with an all-`skip` (0 apply rows) plan is rejected BEFORE running
         `--verify-unapplied` or mutating state (both WITH and WITHOUT `automation_migration_plan_sha256`).
      3) Passing the exact registered plan matching `plan_id` + `plan_sha256` passes binding, runs
         `--verify-unapplied`, and succeeds.
    """
    mig_mod = _load_module("dalton_migrate_b4_r6_h3", MIGRATE_B4_PY)

    def _setup_pending_missing_archive(sub: str, *, include_sha: bool) -> tuple[dict[str, Any], Path, str]:
        h = _build_b4_harness(tmp_path / sub)
        snap = _create_b4_pre_snapshot(h)
        plan_obj = json.loads(h["plan_file"].read_text(encoding="utf-8"))
        plan_sha = mig_mod.compute_plan_sha256(plan_obj)
        h["baseline_file"].write_text(
            json.dumps(
                {
                    "active_batch": "b3b",
                    "rollback_snapshot_dir": None,
                    "pending_transition": {
                        "op": "switch",
                        "from_batch": "b3b",
                        "to_batch": "b4",
                        "snapshot_dir": str(snap),
                        "operation_id": f"sw4-planbind-{sub}",
                    },
                }
            ),
            encoding="utf-8",
        )
        j_doc: dict[str, Any] = {
            "operation": "switch_b4",
            "operation_id": f"sw4-planbind-{sub}",
            "snapshot_dir": str(snap),
            "completed": False,
            "automation_migration_operation_id": f"sw4-planbind-{sub}",
            "automation_migration_state": "pending",
            "automation_migration_plan_id": plan_obj["plan_id"],
            "automation_migration_archive": str(h["cutover_dir"] / "never-created-archive.json"),
            "automation_migration_plan_files": [str(h["plan_file"])],
        }
        if include_sha:
            j_doc["automation_migration_plan_sha256"] = plan_sha
        h["journal_file"].write_text(json.dumps(j_doc), encoding="utf-8")
        return h, snap, plan_sha

    # Case 1: Wrong --plan-file passed -> rejected pre-mutation, DB NOT queried, hints expected plan!
    h1, snap1, _ = _setup_pending_missing_archive("wrong_plan", include_sha=True)
    other_plan = h1["cutover_dir"] / "other-round-plan.json"
    other_payload: dict[str, Any] = {
        "schema_version": 1,
        "plan_id": "plan-b4-other",
        "rows": [
            {
                "automation_id": "auto-other",
                "decision": "apply",
                "original_instruction": "old",
                "target_instruction": "new",
            }
        ],
    }
    other_payload["plan_sha256"] = mig_mod.compute_plan_sha256(other_payload)
    other_plan.write_text(json.dumps(other_payload), encoding="utf-8")

    b1_before = h1["baseline_file"].read_text(encoding="utf-8")
    j1_before = h1["journal_file"].read_text(encoding="utf-8")
    a1_before = h1["adm_file"].read_text(encoding="utf-8")
    r_wrong = subprocess.run(
        [
            "/bin/bash",
            str(ROLLBACK_B4_SH),
            str(snap1),
            "--plan-file",
            str(other_plan),
            "--skip-idle-wait",
            "--no-db-lock",
        ],
        env=h1["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r_wrong.returncode != 0
    assert "0/7 verify-migration-plan-binding" in r_wrong.stderr
    assert str(h1["plan_file"]) in r_wrong.stderr
    assert not h1["migrate_log"].exists(), "must not run --verify-unapplied when plan binding fails"
    assert h1["baseline_file"].read_text(encoding="utf-8") == b1_before
    assert h1["journal_file"].read_text(encoding="utf-8") == j1_before
    assert h1["adm_file"].read_text(encoding="utf-8") == a1_before

    # Case 2: All-skip plan overwriting the same path -> rejected BOTH with sha256 AND without sha256!
    for sub_name, inc_sha in (("all_skip_with_sha", True), ("all_skip_without_sha", False)):
        h2, snap2, _ = _setup_pending_missing_archive(sub_name, include_sha=inc_sha)
        skip_payload: dict[str, Any] = {
            "schema_version": 1,
            "plan_id": "plan-b4-001",
            "rows": [
                {
                    "automation_id": "auto-1",
                    "decision": "skip",
                    "original_instruction": "noop",
                    "target_instruction": "noop",
                }
            ],
        }
        skip_payload["plan_sha256"] = mig_mod.compute_plan_sha256(skip_payload)
        h2["plan_file"].write_text(json.dumps(skip_payload), encoding="utf-8")
        j2_before = h2["journal_file"].read_text(encoding="utf-8")
        a2_before = h2["adm_file"].read_text(encoding="utf-8")
        r_skip = subprocess.run(
            ["/bin/bash", str(ROLLBACK_B4_SH), str(snap2), "--skip-idle-wait", "--no-db-lock"],
            env=h2["env"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert r_skip.returncode != 0, f"{sub_name}: all-skip plan must be rejected"
        assert "0/7 verify-migration-plan-binding" in r_skip.stderr
        assert not h2["migrate_log"].exists()
        assert h2["journal_file"].read_text(encoding="utf-8") == j2_before
        assert h2["adm_file"].read_text(encoding="utf-8") == a2_before

    # Case 3: Exact registered plan matching plan_id + plan_sha256 -> runs --verify-unapplied & succeeds!
    h3, snap3, _ = _setup_pending_missing_archive("exact_registered_plan", include_sha=True)
    r_ok = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap3), "--skip-idle-wait", "--no-db-lock"],
        env=h3["env"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr
    assert "ROLLBACK_B4_OK" in r_ok.stdout
    assert json.loads(h3["migrate_log"].read_text(encoding="utf-8")) == [
        "--verify-unapplied",
        "--plan-file",
        str(h3["plan_file"]),
    ]


def test_r6_grok_high_pre_registration_sigterm_leaves_completed_switch_b4_journal_untouched(
    tmp_path: Path,
) -> None:
    """Grok R5 High:
    If SIGTERM / Ctrl-C arrives during Step 0 (after acquiring `.ops.lock` and installing signal traps,
    BEFORE `1/7 write-journal` writes `operation=rollback_b4`), the rollback script MUST NOT mutate
    `handoff-journal.json`, `baseline-snapshot.json`, or `cutover_admission.json`, MUST release
    `.ops.lock`, and MUST report `"未做任何改动"`.
    """
    h = _build_b4_harness(tmp_path / "sigterm_pre_reg")
    snap = _create_b4_pre_snapshot(h)
    mig_mod = _load_module("dalton_migrate_b4_r6_grok", MIGRATE_B4_PY)
    plan_obj = json.loads(h["plan_file"].read_text(encoding="utf-8"))
    plan_sha = mig_mod.compute_plan_sha256(plan_obj)
    _set_b4_steady_state(
        h,
        snap,
        op_id="sw4-healthy-b4",
        journal_extra={
            "automation_migration_operation_id": "sw4-healthy-b4",
            "automation_migration_state": "pending",
            "automation_migration_plan_id": plan_obj["plan_id"],
            "automation_migration_plan_sha256": plan_sha,
            "automation_migration_archive": str(h["cutover_dir"] / "no-archive.json"),
            "automation_migration_plan_files": [str(h["plan_file"])],
        },
    )
    h["set_ae_lock"]("research_host_8951")

    # Replace DALTON_MIGRATE_B4_BIN with a stub that signals readiness via marker file then sleeps
    # so we deterministically send SIGTERM right inside Step 0 (before 1/7 write-journal!).
    entered_marker = tmp_path / "entered_step0_verify.marker"
    slow_mig = tmp_path / "slow_migrate_stub.sh"
    slow_mig.write_text(
        "#!/usr/bin/env bash\n"
        f'touch "{entered_marker}"\n'
        "sleep 30\n",
        encoding="utf-8",
    )
    slow_mig.chmod(0o755)

    before_journal = h["journal_file"].read_text(encoding="utf-8")
    before_baseline = h["baseline_file"].read_text(encoding="utf-8")
    before_adm = h["adm_file"].read_text(encoding="utf-8")

    proc = subprocess.Popen(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap), "--skip-idle-wait", "--no-db-lock"],
        env={**h["env"], "DALTON_MIGRATE_B4_BIN": str(slow_mig)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        dl = time.monotonic() + 15.0
        while time.monotonic() < dl and not entered_marker.is_file():
            time.sleep(0.05)
        assert entered_marker.is_file(), "rollback script never reached Step 0 --verify-unapplied"
        os.killpg(proc.pid, signal.SIGTERM)
        _out, err = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.wait(timeout=5)

    assert proc.returncode != 0
    assert "未做任何改动" in err or "INTERRUPTED BEFORE STATE CHANGE" in err, err
    # Byte-for-byte zero mutation: healthy completed switch_b4 journal MUST remain completed=True!
    assert h["journal_file"].read_text(encoding="utf-8") == before_journal
    assert h["baseline_file"].read_text(encoding="utf-8") == before_baseline
    assert h["adm_file"].read_text(encoding="utf-8") == before_adm
    j_after = json.loads(h["journal_file"].read_text(encoding="utf-8"))
    assert j_after["operation"] == "switch_b4"
    assert j_after["completed"] is True


def test_r8_codex_high1_real_schema2_plan_seal_preflight_step6_and_rollback_verify_unapplied(
    tmp_path: Path,
) -> None:
    """Round 8 Codex High #1 end-to-end:
    1. Real `migrate_automation_instructions_b4.plan_migration_from_rows` produces schema_version=2 WITH `plan_sha256`;
    2. After §1.3 manual edit (`pending` -> `apply`) before `--seal-plan` (or when `plan_sha256` is stripped),
       `preflight --batch4` rejects BEFORE downtime;
    3. Running real CLI `--seal-plan --plan-file` refreshes `plan_sha256` cleanly offline;
    4. `preflight --batch4` passes on the sealed schema-2 plan;
    5. Step 6 registers `plan_id` + `plan_sha256` (pending, archive missing) -> rollback `--verify-unapplied`
       accepts schema_version=2 and completes with `ROLLBACK_B4_OK`."""
    h = _build_b4_harness(tmp_path)
    mig_mod = _load_module("dalton_migrate_b4_r8_high1", MIGRATE_B4_PY)

    # Step §1.2: produce a REAL schema_version=2 plan via plan_migration_from_rows
    sample_row = {
        "automation_id": "auto-r8-schema2-1",
        "user_id": "user-1",
        "name": "weekly-report",
        "status": "active",
        "instruction": "Use tools.researchdata.finance(route='cn-hk', operation='filings') to fetch disclosures.",
        "additional_context": None,
        "updated_at": "2026-11-30T00:00:00Z",
    }
    plan_obj = mig_mod.plan_migration_from_rows([sample_row], plan_id="plan-r8-schema2")
    assert plan_obj["schema_version"] == 2
    assert isinstance(plan_obj.get("plan_sha256"), str) and len(plan_obj["plan_sha256"]) == 64
    assert plan_obj["plan_sha256"] == mig_mod.compute_plan_sha256(plan_obj)
    assert len(plan_obj["rows"]) == 1
    assert plan_obj["rows"][0]["decision"] == "pending"

    plan_path = h["cutover_dir"] / "b4-automations-plan-r8-schema2.json"
    plan_path.write_text(json.dumps(plan_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    plan_path.chmod(0o600)

    # Step §1.3 manual edit BEFORE --seal-plan -> stale plan_sha256 MUST fail preflight before downtime
    edited = json.loads(plan_path.read_text(encoding="utf-8"))
    edited["rows"][0]["decision"] = "apply"
    plan_path.write_text(json.dumps(edited, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    pf_stale = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "--batch4",
            "--repo",
            str(h["repo"]),
            "--home",
            str(h["home"]),
            "--plan-file",
            str(plan_path),
            "--short-observation-file",
            str(h["short_obs_file"]),
            "--report-json",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert pf_stale.returncode != 0
    rep_stale = json.loads(pf_stale.stdout)
    plan_chk_stale = next(c for c in rep_stale["checks"] if c["check"] == "automation_migration_plan")
    assert plan_chk_stale["status"] == "fail"
    assert "plan_sha256" in plan_chk_stale["detail"]

    # Stripping plan_sha256 completely MUST also fail preflight before downtime
    stripped = dict(edited)
    stripped.pop("plan_sha256", None)
    plan_path.write_text(json.dumps(stripped, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pf_missing = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "--batch4",
            "--repo",
            str(h["repo"]),
            "--home",
            str(h["home"]),
            "--plan-file",
            str(plan_path),
            "--short-observation-file",
            str(h["short_obs_file"]),
            "--report-json",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert pf_missing.returncode != 0
    rep_missing = json.loads(pf_missing.stdout)
    plan_chk_missing = next(c for c in rep_missing["checks"] if c["check"] == "automation_migration_plan")
    assert plan_chk_missing["status"] == "fail"
    assert "plan_sha256" in plan_chk_missing["detail"]

    # Step §1.3 seal via real CLI `--seal-plan` (offline, no DB needed)
    seal_res = subprocess.run(
        [
            sys.executable,
            str(MIGRATE_B4_PY),
            "--seal-plan",
            "--plan-file",
            str(plan_path),
        ],
        env={**h["env"], "PYTHONPATH": str(REPO_ROOT)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert seal_res.returncode == 0, seal_res.stderr
    seal_out = json.loads(seal_res.stdout)
    assert seal_out["mode"] == "seal_plan"
    assert seal_out["schema_version"] == 2
    assert seal_out["plan_id"] == "plan-r8-schema2"
    sealed_plan = json.loads(plan_path.read_text(encoding="utf-8"))
    assert sealed_plan["plan_sha256"] == seal_out["plan_sha256"]
    assert sealed_plan["plan_sha256"] == mig_mod.compute_plan_sha256(sealed_plan)

    # Step §1.5 preflight --batch4 now passes on the sealed schema-2 plan
    pf_ok = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "--batch4",
            "--repo",
            str(h["repo"]),
            "--home",
            str(h["home"]),
            "--plan-file",
            str(plan_path),
            "--short-observation-file",
            str(h["short_obs_file"]),
            "--report-json",
        ],
        env=h["env"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert pf_ok.returncode == 0, pf_ok.stdout + pf_ok.stderr
    rep_ok = json.loads(pf_ok.stdout)
    assert rep_ok["ok"] is True

    # Step 6 pending registration + rollback missing-archive `--verify-unapplied` on schema-2 plan
    snap = _create_b4_pre_snapshot(h)
    _set_b4_steady_state(
        h,
        snap,
        op_id="sw4-r8-schema2",
        journal_extra={
            "automation_migration_operation_id": "sw4-r8-schema2",
            "automation_migration_state": "pending",
            "automation_migration_plan_id": sealed_plan["plan_id"],
            "automation_migration_plan_sha256": sealed_plan["plan_sha256"],
            "automation_migration_archive": str(h["cutover_dir"] / "missing-archive-r8.json"),
            "automation_migration_plan_files": [str(plan_path)],
        },
    )
    h["set_ae_lock"]("research_host_8951")

    rb = subprocess.run(
        ["/bin/bash", str(ROLLBACK_B4_SH), str(snap), "--skip-idle-wait", "--no-db-lock"],
        env=h["env"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert rb.returncode == 0, rb.stdout + rb.stderr
    assert "ROLLBACK_B4_OK" in rb.stdout
    mig_argv = json.loads(h["migrate_log"].read_text(encoding="utf-8"))
    assert "--verify-unapplied" in mig_argv and str(plan_path) in mig_argv


def test_r8_codex_high2_preflight_blocks_outdated_8950_before_prepare_probe_and_deploy_main_covers_8950(
    tmp_path: Path,
) -> None:
    """Round 8 Codex High #2:
    1. When standalone `:8950` alphaengine-mcp is outdated (its read-only `tools/list` schema for
       `auth_status` lacks `read_only`), `preflight --batch4` MUST fail closed BEFORE invoking
       `:8960/internal/ai-finance/prepare-probe` (zero Keychain/state/alert side effects);
    2. `deploy_main.sh --bridge` covers `com.dalton.alphaengine-mcp` (`:8950`) when loaded in launchd,
       including `wait_alphaengine_mcp_health` (read-only `tools/list`) and `revert_deploy`."""
    h = _build_b4_harness(tmp_path)

    # Part 1: Outdated :8950 MUST fail closed before prepare-probe is ever called
    pf = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PY),
            "--batch4",
            "--repo",
            str(h["repo"]),
            "--home",
            str(h["home"]),
            "--plan-file",
            str(h["plan_file"]),
            "--short-observation-file",
            str(h["short_obs_file"]),
            "--report-json",
        ],
        env={**h["env"], "FAKE_AE_MCP_OUTDATED_8950": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert pf.returncode != 0
    rep = json.loads(pf.stdout)
    chk = next(c for c in rep["checks"] if c["check"] == "pre_cutover_ingest_preview")
    assert chk["status"] == "fail"
    assert "read_only" in chk["detail"]
    assert "com.dalton.alphaengine-mcp" in chk["detail"]

    st = json.loads(h["state_file"].read_text(encoding="utf-8"))
    events = st.get("events") or []
    assert "ae_mcp_tools_list:8950" in events
    assert "ai_finance_prepare_probe:8960" not in events

    # Part 2: Verify deploy_main.sh --bridge has com.dalton.alphaengine-mcp restart + health + revert
    deploy_src = DEPLOY_MAIN_SH.read_text(encoding="utf-8")
    assert '_is_launchd_service_loaded "com.dalton.alphaengine-mcp"' in deploy_src
    assert 'launchctl kickstart -k "gui/$(id -u)/com.dalton.alphaengine-mcp"' in deploy_src
    assert "wait_alphaengine_mcp_health" in deploy_src

    # Runtime verification of wait_alphaengine_mcp_health via DALTON_DEPLOY_LIB_ONLY=1 against fake curl
    fake_bin_dir = str(Path(h["env"]["CURL_BIN"]).parent)
    deploy_env = {
        **h["env"],
        "PATH": f"{fake_bin_dir}:{h['env'].get('PATH', '')}",
        "DALTON_REPO_ROOT": str(REPO_ROOT),
        "DALTON_DEPLOY_LIB_ONLY": "1",
    }
    health_ok = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f'source "{DEPLOY_MAIN_SH}" && wait_alphaengine_mcp_health 2',
        ],
        env=deploy_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert health_ok.returncode == 0, health_ok.stdout + health_ok.stderr
    assert "alphaengine-mcp health ok" in health_ok.stdout

    health_fail = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f'source "{DEPLOY_MAIN_SH}" && wait_alphaengine_mcp_health 1',
        ],
        env={**deploy_env, "FAKE_AE_MCP_DOWN_8950": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert health_fail.returncode != 0
    assert "alphaengine-mcp health: failed" in health_fail.stdout


def test_r10_codex_high_runbook_step1_and_step6_verify_plan_command_chains(
    tmp_path: Path,
) -> None:
    """Round 10 Codex High: execute the ACTUAL Step 1 and Step 6 bash command chains extracted
    verbatim from BATCH4_CONNECTORS_SWITCH_RUNBOOK.md and verify:
    1. Neither block uses `eval "$(...)"` (swallowed Python exit code anti-pattern);
    2. Step 1 rejects pending rows, stale/missing plan_sha256, and missing plan files (non-zero exit,
       `verify-switch-ready` never passes, stale PLAN_ID/PLAN_SHA256 cleared), and passes on a sealed plan;
    3. Step 6 rejects pending rows, stale/missing plan_sha256, empty/stale/mismatched PLAN_ID/PLAN_SHA256
       (non-zero exit, `handoff-journal.json` untouched, `--apply` never called), and passes only when
       the plan on disk matches the sealed zero-pending plan verified in Step 1."""
    runbook_text = RUNBOOK_B4_MD.read_text(encoding="utf-8")

    # Extract actual Step 1 bash block
    m_step1 = re.search(
        r"### 第 1 步：[^\n]*\n.*?```bash\n(.*?)\n```",
        runbook_text,
        re.DOTALL,
    )
    assert m_step1 is not None, "Could not locate Step 1 bash block in runbook"
    step1_cmd = m_step1.group(1)
    assert 'eval "$(' not in step1_cmd
    assert "--verify-plan" in step1_cmd

    # Extract actual Step 6 item 5 bash block (journal-set pending + --apply)
    step6_blocks = re.findall(r"```bash\n(.*?)\n```", runbook_text, re.DOTALL)
    step6_matches = [
        b
        for b in step6_blocks
        if "automation_migration_state=pending" in b and "--apply" in b
    ]
    assert len(step6_matches) == 1, f"Expected exactly 1 Step 6 migration bash block, found {len(step6_matches)}"
    step6_cmd = step6_matches[0]
    assert 'eval "$(' not in step6_cmd
    assert "--verify-plan" in step6_cmd
    assert "--expected-plan-id" in step6_cmd
    assert "--expected-plan-sha256" in step6_cmd

    h = _build_b4_harness(tmp_path)
    mig_mod = _load_module("dalton_migrate_b4_r10", MIGRATE_B4_PY)

    # Set up `.venv/bin/python` inside h["repo"] so runbook commands run verbatim from h["repo"].
    # Intercept ONLY `migrate_automation_instructions_b4.py --apply` to record invocations without a live DB;
    # every other invocation (`--verify-plan`, `preflight.py`, etc.) runs the real script via sys.executable.
    apply_calls_file = tmp_path / "step6_apply_calls.json"
    venv_bin = h["repo"] / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    _write_exec(
        venv_bin / "python",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, sys
            from pathlib import Path

            args = sys.argv[1:]
            if (
                len(args) >= 2
                and args[0].endswith("migrate_automation_instructions_b4.py")
                and "--apply" in args
            ):
                log_p = Path({str(apply_calls_file)!r})
                calls = json.loads(log_p.read_text(encoding="utf-8")) if log_p.is_file() else []
                calls.append(args)
                log_p.write_text(json.dumps(calls, indent=2), encoding="utf-8")
                print(json.dumps({{"ok": True, "mode": "apply", "updated_count": 1}}))
                sys.exit(0)
            os.execv({sys.executable!r}, [{sys.executable!r}] + args)
            """
        ),
    )

    # Provide a tiny `git` shim for Step 1's `rh_persist_recovery_bin "$(git rev-parse HEAD)"`
    shim_bin = tmp_path / "runbook_bin"
    shim_bin.mkdir()
    _write_exec(
        shim_bin / "git",
        "#!/bin/bash\n"
        'if [ "$1" = "rev-parse" ] && [ "$2" = "HEAD" ]; then echo "0123456789abcdef0123456789abcdef01234567"; exit 0; fi\n'
        'exec /usr/bin/git "$@"\n',
    )
    run_env = {
        **h["env"],
        "PATH": f"{shim_bin}:{h['env'].get('PATH', '')}",
        "DALTON_PYTHON_BIN": str(venv_bin / "python"),
    }

    # Build a real schema-2 plan using plan_migration_from_rows
    sample_row = {
        "automation_id": "auto-r10-runbook-1",
        "user_id": "user-1",
        "name": "weekly-report",
        "status": "active",
        "instruction": "Use tools.researchdata.finance(route='cn-hk', operation='filings') to fetch disclosures.",
        "additional_context": None,
        "updated_at": "2026-11-30T00:00:00Z",
    }
    pending_plan = mig_mod.plan_migration_from_rows([sample_row], plan_id="plan-r10-pending")
    assert pending_plan["rows"][0]["decision"] == "pending"
    assert pending_plan["plan_sha256"] == mig_mod.compute_plan_sha256(pending_plan)

    sealed_plan_path = h["cutover_dir"] / "plan-r10-sealed.json"
    edited_plan = json.loads(json.dumps(pending_plan))
    edited_plan["plan_id"] = "plan-r10-sealed"
    edited_plan["rows"][0]["decision"] = "apply"
    edited_plan["plan_sha256"] = mig_mod.compute_plan_sha256(edited_plan)
    sealed_plan_path.write_text(json.dumps(edited_plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sealed_plan_path.chmod(0o600)

    stale_plan_path = h["cutover_dir"] / "plan-r10-stale.json"
    stale_plan = json.loads(json.dumps(edited_plan))
    stale_plan["plan_sha256"] = "0" * 64
    stale_plan_path.write_text(json.dumps(stale_plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    stale_plan_path.chmod(0o600)

    pending_plan_path = h["cutover_dir"] / "plan-r10-pending.json"
    pending_plan_path.write_text(json.dumps(pending_plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pending_plan_path.chmod(0o600)

    other_sealed_path = h["cutover_dir"] / "plan-r10-other.json"
    other_plan = json.loads(json.dumps(edited_plan))
    other_plan["plan_id"] = "plan-r10-other"
    other_plan["plan_sha256"] = mig_mod.compute_plan_sha256(other_plan)
    other_sealed_path.write_text(json.dumps(other_plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    other_sealed_path.chmod(0o600)

    def _run_step1(plan_path: Path, *, pre_plan_id: str = "stale-id", pre_plan_sha: str = "stale-sha") -> subprocess.CompletedProcess[str]:
        script = (
            f'cd "{h["repo"]}"\n'
            f'PLAN_FILE="{plan_path}"\n'
            f'PLAN_ID="{pre_plan_id}"\n'
            f'PLAN_SHA256="{pre_plan_sha}"\n'
            f"{step1_cmd}\n"
            "rc=$?\n"
            'echo "__AFTER_STEP1__ rc=$rc PLAN_ID=${PLAN_ID:-} PLAN_SHA256=${PLAN_SHA256:-}"\n'
            "exit $rc\n"
        )
        return subprocess.run(
            ["/bin/bash", "-c", script],
            env=run_env,
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )

    # --- Step 1 negative cases (actual runbook command chain) ---
    # 1a) Re-generated plan with valid self-digest but `pending` row -> MUST fail Step 1
    r1_pending = _run_step1(pending_plan_path)
    assert r1_pending.returncode != 0, r1_pending.stdout + r1_pending.stderr
    assert "pending" in r1_pending.stderr
    assert '"ok": true' not in r1_pending.stdout
    assert "PLAN_ID= PLAN_SHA256=" in r1_pending.stdout

    # 1b) Unsealed / stale plan_sha256 -> MUST fail Step 1 and clear stale PLAN_ID/PLAN_SHA256
    r1_stale = _run_step1(stale_plan_path)
    assert r1_stale.returncode != 0, r1_stale.stdout + r1_stale.stderr
    assert "plan_sha256" in r1_stale.stderr
    assert '"ok": true' not in r1_stale.stdout
    assert "PLAN_ID= PLAN_SHA256=" in r1_stale.stdout

    # 1c) Missing plan file -> MUST fail Step 1
    r1_missing = _run_step1(h["cutover_dir"] / "does-not-exist.json")
    assert r1_missing.returncode != 0, r1_missing.stdout + r1_missing.stderr
    assert '"ok": true' not in r1_missing.stdout

    # 1d) Valid sealed zero-pending schema-2 plan -> Step 1 passes and exports verified ID & SHA256
    r1_ok = _run_step1(sealed_plan_path)
    assert r1_ok.returncode == 0, r1_ok.stdout + r1_ok.stderr
    assert '"ok": true' in r1_ok.stdout
    assert f"PLAN_ID={edited_plan['plan_id']} PLAN_SHA256={edited_plan['plan_sha256']}" in r1_ok.stdout

    # --- Step 6 negative & positive cases (actual runbook command chain) ---
    # Prepare in-progress switch_b4 journal state (as after Steps 2-5)
    snap = _create_b4_pre_snapshot(h)
    _set_b4_steady_state(h, snap, op_id="sw4-r10-step6")
    # Re-open in-progress switch_b4 state with gate closed
    j_init = json.loads(h["journal_file"].read_text(encoding="utf-8"))
    j_init["completed"] = False
    j_init["phase"] = "switching_alphaengine_owner"
    h["journal_file"].write_text(json.dumps(j_init, indent=2) + "\n", encoding="utf-8")

    def _run_step6(plan_path: Path, *, plan_id: str, plan_sha: str) -> subprocess.CompletedProcess[str]:
        script = (
            f'cd "{h["repo"]}"\n'
            'source scripts/dalton/ops/prod/_research_host_handoff_lib.sh\n'
            'rh_acquire_ops_lock "manual_switch_b4"\n'
            'OP_ID="sw4-r10-step6"\n'
            f'PLAN_FILE="{plan_path}"\n'
            f'PLAN_ID="{plan_id}"\n'
            f'PLAN_SHA256="{plan_sha}"\n'
            f"{step6_cmd}\n"
            "rc=$?\n"
            "rh_release_ops_lock || true\n"
            "exit $rc\n"
        )
        return subprocess.run(
            ["/bin/bash", "-c", script],
            env=run_env,
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )

    before_journal = h["journal_file"].read_text(encoding="utf-8")

    # 2a) Stale plan_sha256 -> Step 6 MUST fail without touching journal or calling --apply
    r6_stale = _run_step6(stale_plan_path, plan_id=edited_plan["plan_id"], plan_sha=edited_plan["plan_sha256"])
    assert r6_stale.returncode != 0, r6_stale.stdout + r6_stale.stderr
    assert "plan_sha256" in r6_stale.stderr
    assert h["journal_file"].read_text(encoding="utf-8") == before_journal
    assert not apply_calls_file.exists()

    # 2b) Plan containing `pending` row -> Step 6 MUST fail without touching journal or calling --apply
    r6_pending = _run_step6(pending_plan_path, plan_id=pending_plan["plan_id"], plan_sha=pending_plan["plan_sha256"])
    assert r6_pending.returncode != 0, r6_pending.stdout + r6_pending.stderr
    assert "pending" in r6_pending.stderr
    assert h["journal_file"].read_text(encoding="utf-8") == before_journal
    assert not apply_calls_file.exists()

    # 2c) Empty PLAN_ID/PLAN_SHA256 (e.g. Step 1 skipped or failed) -> MUST fail without touching journal or calling --apply
    r6_empty = _run_step6(sealed_plan_path, plan_id="", plan_sha="")
    assert r6_empty.returncode != 0, r6_empty.stdout + r6_empty.stderr
    assert h["journal_file"].read_text(encoding="utf-8") == before_journal
    assert not apply_calls_file.exists()

    # 2d) Plan on disk swapped to another sealed plan (different ID/SHA from Step 1) -> MUST fail without touching journal or calling --apply
    r6_swapped = _run_step6(other_sealed_path, plan_id=edited_plan["plan_id"], plan_sha=edited_plan["plan_sha256"])
    assert r6_swapped.returncode != 0, r6_swapped.stdout + r6_swapped.stderr
    assert "不一致" in r6_swapped.stderr
    assert h["journal_file"].read_text(encoding="utf-8") == before_journal
    assert not apply_calls_file.exists()

    # 2e) Exact verified sealed plan matching Step 1's PLAN_ID & PLAN_SHA256 -> Step 6 registers & applies
    r6_ok = _run_step6(sealed_plan_path, plan_id=edited_plan["plan_id"], plan_sha=edited_plan["plan_sha256"])
    assert r6_ok.returncode == 0, r6_ok.stdout + r6_ok.stderr
    j_after = json.loads(h["journal_file"].read_text(encoding="utf-8"))
    assert j_after["automation_migration_plan_id"] == edited_plan["plan_id"]
    assert j_after["automation_migration_plan_sha256"] == edited_plan["plan_sha256"]
    assert j_after["automation_migration_state"] == "applied"
    apply_calls = json.loads(apply_calls_file.read_text(encoding="utf-8"))
    assert len(apply_calls) == 1
    assert "--apply" in apply_calls[0] and str(sealed_plan_path) in apply_calls[0]
