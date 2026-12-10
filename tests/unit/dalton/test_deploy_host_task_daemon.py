"""Unit tests for deploy_main.sh --bridge & check_bridge.sh host-task-daemon integration:
- skips self-test, drain, kickstart, and /healthz when com.dalton.host-task-daemon is not loaded
- reads --env-file from installed LaunchAgent plist (falling back to HOST_TASK_DAEMON_ENV_FILE)
- validates timeout/poll config before touching services (WARNs + uses defaults on non-positive-int)
- redacts secret literals from pre-deploy self-test failure output via redact_text
- when loaded, enforces order: pre-deploy -B --self-test -> bridge restart -> POST /admin/drain -> kickstart -> /healthz
- never leaks admin tokens in any fake command argv trace or stdout/stderr
- on drain 409 / 401 / 403 / curl failure: calls POST /admin/undrain, warns, sets host_task_daemon_touched=0
  and host_task_daemon_skipped=1, does NOT kickstart or revert, and continues deployment
- on /healthz failure after kickstart: reverts code/.venv and re-kickstarts only when HOST_TASK_DAEMON_RESTARTED=1
  and uv sync succeeded (skips kickstart when revert uv sync fails)
- on migration-blocked auto-revert: undrains if drained-but-not-restarted and prints daemon kickstart recovery line
- check_bridge.sh probes :8952/healthz when loaded (all 4 fields) and skips (without parsing port) when unloaded
"""

from __future__ import annotations

from datetime import datetime
import http.client
from io import BytesIO
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
from typing import Any
import urllib.error
import urllib.request
from unittest.mock import create_autospec

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEPLOY_SCRIPT = _REPO_ROOT / "scripts/dalton/ops/prod/deploy_main.sh"
_CHECK_BRIDGE_SCRIPT = _REPO_ROOT / "scripts/dalton/check_bridge.sh"

_TEST_DAEMON_TOKEN = "htd-admin-secret-4c3b2a1908f7e6d5"
_TEST_FALLBACK_TOKEN = "bridge-admin-fallback-9988776655aa"


def _write_plist(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        plistlib.dump(payload, fh)


def _setup_host_task_daemon_deploy_env(
    tmp_path: Path,
    *,
    daemon_loaded: bool = True,
    bridge_loaded: bool = True,
    daemon_env_content: str | None = None,
    plist_env_file: Path | None = None,
    expected_daemon_token: str = _TEST_DAEMON_TOKEN,
    daemon_self_test_fail: bool = False,
    daemon_self_test_leak_token: str = "",
    drain_mode: str = "ok",  # ok | 409 | 401 | 403 | curl_fail
    daemon_kickstart_fail: bool = False,
    revert_uv_sync_fail: bool = False,
    forward_uv_sync_fail: bool = False,
    with_migration_change: bool = False,
    forward_healthz: dict[str, Any] | None = None,
    revert_healthz: dict[str, Any] | None = None,
    clock_step_s: int = 1,
) -> dict[str, Any]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)

    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.name", "Test"], check=True)

    (seed / "src/dalton/migrations/versions").mkdir(parents=True)
    (seed / "migrations/versions").mkdir(parents=True)
    (seed / "src/dalton/migrations/versions/d040_base.py").write_text(
        "revision = 'd040'\ndown_revision = None\n",
        encoding="utf-8",
    )
    (seed / "migrations/versions/146_base.py").write_text(
        "revision = '146'\ndown_revision = None\n",
        encoding="utf-8",
    )
    (seed / "scripts/dalton/ops/prod").mkdir(parents=True)
    (seed / "scripts/dalton/research_runtime").mkdir(parents=True)
    (seed / "scripts/dalton/research_runtime/.keep").write_text("", encoding="utf-8")
    (seed / "web").mkdir(parents=True)
    (seed / "web/.keep").write_text("", encoding="utf-8")
    (seed / "deploy/dalton").mkdir(parents=True)
    (seed / "deploy/dalton/Caddyfile").write_text(
        ':8088 {\n  handle /__edge_health {\n    respond "dalton-edge-ok releases-v1" 200\n  }\n}\n',
        encoding="utf-8",
    )
    (seed / "docker-compose.yml").write_text("services:\n  backend:\n    image: test\n", encoding="utf-8")
    (seed / "docker-compose.dalton.yml").write_text(
        "services:\n  edge:\n    volumes:\n      - ./web/releases:/srv-releases:ro\n",
        encoding="utf-8",
    )
    (seed / "app.py").write_text("v1\n", encoding="utf-8")

    events_trace = tmp_path / "events.trace"
    curl_argv_trace = tmp_path / "curl_argv.trace"
    launchctl_argv_trace = tmp_path / "launchctl_argv.trace"
    self_test_trace = tmp_path / "self_test.trace"

    shutil.copy2(_DEPLOY_SCRIPT, seed / "scripts/dalton/ops/prod/deploy_main.sh")
    shutil.copy2(
        _REPO_ROOT / "scripts/dalton/ops/prod/backend_busy_threads.sql",
        seed / "scripts/dalton/ops/prod/backend_busy_threads.sql",
    )
    (seed / "scripts/standalone").mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        _REPO_ROOT / "scripts/standalone/pg_incremental_lib.py",
        seed / "scripts/standalone/pg_incremental_lib.py",
    )
    wait_idle = seed / "scripts/dalton/ops/prod/wait_backend_idle.sh"
    wait_idle.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    wait_idle.chmod(0o755)
    (seed / "scripts/dalton/build_frontend_prod.sh").write_text(
        """#!/bin/bash
set -euo pipefail
out_dir="web/dist"
while [ $# -gt 0 ]; do
  case "$1" in
    --require-supabase) ;;
    --out-dir) out_dir="$2"; shift ;;
    --out-dir=*) out_dir="${1#--out-dir=}" ;;
  esac
  shift
done
mkdir -p "${out_dir}/assets" "${out_dir}/help"
echo '<!doctype html><div id="root">v2</div><script type="module" src="/assets/index-v2.js"></script>' > "${out_dir}/index.html"
echo '{"build":"index-v2.js"}' > "${out_dir}/version.json"
echo 'console.log("v2");' > "${out_dir}/assets/index-v2.js"
echo '<h1>Help</h1>' > "${out_dir}/help/index.html"
echo 'OK: Production bundle'
exit 0
""",
        encoding="utf-8",
    )
    (seed / "scripts/dalton/check_public_edge.sh").write_text("#!/bin/bash\necho 'edge ok'\nexit 0\n", encoding="utf-8")

    (seed / "scripts/dalton/researchdata_bridge.py").write_text(
        f"""import sys
with open({str(events_trace)!r}, "a", encoding="utf-8") as fh:
    fh.write("self_test:bridge\\n")
if "--self-test" in sys.argv:
    print("researchdata-bridge self-test ok")
    sys.exit(0)
""",
        encoding="utf-8",
    )

    daemon_v1 = f"""import os, sys
with open({str(self_test_trace)!r}, "a", encoding="utf-8") as fh:
    fh.write(f"host_task_daemon:argv={{sys.argv[1:]}}:dont_write={{sys.dont_write_bytecode}}\\n")
with open({str(events_trace)!r}, "a", encoding="utf-8") as fh:
    fh.write("self_test:host_task_daemon\\n")
if "--self-test" in sys.argv:
    print("com.dalton.host-task-daemon self-test ok (v1)")
    sys.exit(0)
"""
    (seed / "scripts/dalton/ops/prod/host_task_daemon.py").write_text(daemon_v1, encoding="utf-8")

    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "v1"], check=True)
    subprocess.run(["git", "-C", str(seed), "branch", "-M", "dalton/main"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "-u", "origin", "dalton/main"], check=True)
    v1 = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "-q", "-b", "dalton/main", str(origin), str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)

    rel_v1 = repo / "web/releases/v1-initial"
    (rel_v1 / "assets").mkdir(parents=True)
    (rel_v1 / "help").mkdir(parents=True)
    (rel_v1 / "index.html").write_text(
        '<!doctype html><div id="root">v1</div><script type="module" src="/assets/index-v1.js"></script>\n',
        encoding="utf-8",
    )
    (rel_v1 / "version.json").write_text('{"build":"index-v1.js"}\n', encoding="utf-8")
    (rel_v1 / "assets/index-v1.js").write_text('console.log("v1");\n', encoding="utf-8")
    (rel_v1 / "help/index.html").write_text("<h1>Help</h1>\n", encoding="utf-8")
    (rel_v1 / ".deploy-own-assets").write_text("index-v1.js\n", encoding="utf-8")
    os.symlink("v1-initial", repo / "web/releases/current")

    (repo / ".venv/bin").mkdir(parents=True, exist_ok=True)
    (repo / ".venv/bin/python").symlink_to(sys.executable)

    cfg_dir = tmp_path / ".config/dalton"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    bridge_env_file = cfg_dir / "researchdata-bridge.env"
    bridge_env_file.write_text(
        f'DALTON_BRIDGE_ADMIN_TOKEN="{_TEST_FALLBACK_TOKEN}"\n',
        encoding="utf-8",
    )
    daemon_env_file = cfg_dir / "host-task-daemon.env"
    if daemon_env_content is not None:
        daemon_env_file.write_text(daemon_env_content, encoding="utf-8")
    else:
        daemon_env_file.write_text(
            f'DALTON_HOST_TASK_ADMIN_TOKEN="{_TEST_DAEMON_TOKEN}"\n',
            encoding="utf-8",
        )
    (repo / ".env").write_text("DALTON_HOST_PLATFORM=macos\n", encoding="utf-8")

    launch_agents_dir = tmp_path / "Library/LaunchAgents"
    if plist_env_file is not None:
        _write_plist(
            launch_agents_dir / "com.dalton.host-task-daemon.plist",
            {
                "Label": "com.dalton.host-task-daemon",
                "ProgramArguments": [
                    str(repo / ".venv/bin/python"),
                    str(repo / "scripts/dalton/ops/prod/host_task_daemon.py"),
                    "--env-file",
                    str(plist_env_file),
                ],
                "WorkingDirectory": str(repo),
                "EnvironmentVariables": {
                    "PYTHONPATH": f"{repo}/src:{repo}",
                    "DALTON_HOST_TASK_DAEMON_ENV_FILE": str(plist_env_file),
                },
            },
        )

    # Push v2
    (seed / "app.py").write_text("v2\n", encoding="utf-8")
    if daemon_self_test_fail:
        leak_stmt = (
            f"print('DALTON_HOST_TASK_ADMIN_TOKEN={daemon_self_test_leak_token}', file=sys.stderr)\n"
            f"print('bare-leak {daemon_self_test_leak_token}', file=sys.stderr)\n"
            if daemon_self_test_leak_token
            else ""
        )
        (seed / "scripts/dalton/ops/prod/host_task_daemon.py").write_text(
            f"""import sys
with open({str(events_trace)!r}, "a", encoding="utf-8") as fh:
    fh.write("self_test:host_task_daemon\\n")
{leak_stmt}print("RuntimeError: broken host_task_daemon config", file=sys.stderr)
sys.exit(1)
""",
            encoding="utf-8",
        )
    if with_migration_change:
        (seed / "src/dalton/migrations/versions/d042_next.py").write_text(
            "revision = 'd042'\ndown_revision = 'd040'\n",
            encoding="utf-8",
        )
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "v2"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)
    v2 = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    real_git = shutil.which("git")
    assert real_git

    clock_file = tmp_path / "clock.epoch"
    clock_file.write_text("1764150000", encoding="utf-8")
    ts_seq_file = tmp_path / "ts.seq"
    ts_seq_file.write_text("0", encoding="utf-8")
    (fake_bin / "date").write_text(
        f"""#!/bin/bash
set -euo pipefail
if [ "${{1:-}}" = "+%s" ]; then
  cur=$(cat "{clock_file}")
  next=$((cur + {clock_step_s}))
  echo "$next" > "{clock_file}"
  echo "$cur"
  exit 0
elif [ "${{1:-}}" = "-u" ] && [ "${{2:-}}" = "+%Y%m%dT%H%M%SZ" ]; then
  seq=$(( $(cat "{ts_seq_file}") + 1 ))
  echo "$seq" > "{ts_seq_file}"
  printf '20261128T1000%02dZ\\n' "$seq"
  exit 0
elif [ "${{1:-}}" = "+%T" ]; then
  echo "10:00:00"
  exit 0
fi
exec /bin/date "$@"
""",
        encoding="utf-8",
    )

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    backup_log = tmp_path / "pg-backup.log"
    backup_log.write_text(f"{now_str} ok  16G /backups/prev.dump\n", encoding="utf-8")
    basebackup_log = tmp_path / "pg-basebackup.log"
    incr_script = tmp_path / "pg_incremental_backup.sh"
    full_dir = tmp_path / "pg-base/full-htd-root"
    incr_dir = tmp_path / "pg-base/incr-htd-deploy"
    incr_meta = tmp_path / "pg-base/meta"
    incr_script.write_text(
        f"""#!/bin/bash
set -euo pipefail
mkdir -p "{full_dir}" "{incr_dir}" "{incr_meta}"
printf '{{"PostgreSQL-Backup-Manifest-Version":2}}\\n' > "{full_dir}/backup_manifest"
_fsha="$(shasum -a 256 "{full_dir}/backup_manifest" | awk '{{print $1}}')"
printf '{{"backup_id":"full-htd-root","kind":"full","tag":"weekly","chain_full_id":"full-htd-root","parent_id":null,"verified":true,"manifest_sha256":"%s"}}\\n' "$_fsha" > "{incr_meta}/full-htd-root.json"
printf '{{"PostgreSQL-Backup-Manifest-Version":2}}\\n' > "{incr_dir}/backup_manifest"
_msha="$(shasum -a 256 "{incr_dir}/backup_manifest" | awk '{{print $1}}')"
printf '{{"backup_id":"incr-htd-deploy","kind":"incremental","tag":"deploy","chain_full_id":"full-htd-root","parent_id":"full-htd-root","verified":true,"manifest_sha256":"%s"}}\\n' "$_msha" > "{incr_meta}/incr-htd-deploy.json"
echo "{now_str} ok  32.0M {incr_dir} id=incr-htd-deploy kind=incremental tag=deploy verified=true"
""",
        encoding="utf-8",
    )
    incr_script.chmod(0o755)

    bridge_ks_count = tmp_path / "bridge_ks.count"
    bridge_ks_count.write_text("0", encoding="utf-8")
    daemon_ks_count = tmp_path / "daemon_ks.count"
    daemon_ks_count.write_text("0", encoding="utf-8")
    daemon_hz_count = tmp_path / "daemon_hz.count"
    daemon_hz_count.write_text("0", encoding="utf-8")
    reverted_flag = tmp_path / "reverted.flag"

    healthy_payload = {
        "ok": True,
        "owner_lock_held": True,
        "draining": False,
        "fence_lost": False,
        "active_runs": 0,
    }
    fwd_healthz_file = tmp_path / "fwd_healthz.json"
    fwd_healthz_file.write_text(
        json.dumps(forward_healthz if forward_healthz is not None else healthy_payload),
        encoding="utf-8",
    )
    rev_healthz_file = tmp_path / "rev_healthz.json"
    rev_healthz_file.write_text(
        json.dumps(revert_healthz if revert_healthz is not None else healthy_payload),
        encoding="utf-8",
    )

    (fake_bin / "git").write_text(
        f"""#!/bin/bash
set -euo pipefail
if [ "${{1:-}}" = "reset" ]; then
  echo "git:reset" >> "{events_trace}"
  echo "1" > "{reverted_flag}"
fi
exec "{real_git}" "$@"
""",
        encoding="utf-8",
    )

    (fake_bin / "launchctl").write_text(
        f"""#!/bin/bash
set -euo pipefail
echo "$*" >> "{launchctl_argv_trace}"
case "${{1:-}}" in
  print)
    if [[ "$*" == *"com.dalton.host-task-daemon"* ]]; then
      if [ "{1 if daemon_loaded else 0}" = "1" ]; then
        echo "state = running"
        echo "pid = 4242"
        exit 0
      fi
      exit 113
    fi
    if [[ "$*" == *"com.dalton.researchdata-bridge"* ]]; then
      [ "{1 if bridge_loaded else 0}" = "1" ] && {{ echo "state = running"; exit 0; }}
      exit 113
    fi
    if [[ "$*" == *"com.dalton.research-host"* ]] || [[ "$*" == *"com.dalton.alphaengine-mcp"* ]]; then
      exit 113
    fi
    exit 1
    ;;
  kickstart)
    if [[ "$*" == *"com.dalton.researchdata-bridge"* ]]; then
      c=$(( $(cat "{bridge_ks_count}") + 1 ))
      echo "$c" > "{bridge_ks_count}"
      echo "launchctl:kickstart:bridge:#${{c}}" >> "{events_trace}"
      exit 0
    elif [[ "$*" == *"com.dalton.host-task-daemon"* ]]; then
      c=$(( $(cat "{daemon_ks_count}") + 1 ))
      echo "$c" > "{daemon_ks_count}"
      echo "launchctl:kickstart:host-task-daemon:#${{c}}" >> "{events_trace}"
      if [ "$c" -eq 1 ] && [ "{1 if daemon_kickstart_fail else 0}" = "1" ]; then
        exit 1
      fi
      exit 0
    fi
    exit 0
    ;;
  list)
    echo "123 0 com.dalton.researchdata-bridge"
    if [ "{1 if daemon_loaded else 0}" = "1" ]; then
      echo "4242 0 com.dalton.host-task-daemon"
    fi
    exit 0
    ;;
esac
exit 0
""",
        encoding="utf-8",
    )

    (fake_bin / "docker").write_text(
        f"""#!/bin/bash
set -euo pipefail
case "${{1:-}}" in
  restart)
    echo "docker:restart:$*" >> "{events_trace}"
    exit 0
    ;;
  inspect)
    if [[ "$*" == *"com.docker.compose.project"* ]]; then
      echo "dalton-langalpha"
      exit 0
    fi
    echo "backend mem_limit=6442450944"
    exit 0
    ;;
  ps)
    echo "cid-123"
    exit 0
    ;;
  logs)
    echo "log line"
    exit 0
    ;;
  exec)
    if [[ "$*" == *"src.server.ops.drain"* ]]; then
      if [[ "$*" == *" status"* ]]; then
        echo '{{"draining":true,"expired":false,"remaining_seconds":900,"in_progress_conversations":0,"in_progress_subagents":0,"claimed_pending_automations":0,"running_automations":0,"pending_automations":0,"idle":true,"in_progress_items":[]}}'
      else
        echo '{{"draining":true}}'
      fi
      exit 0
    elif [[ "$*" == *"DALTON_DRAIN_STOPPED"* ]]; then
      echo "DALTON_DRAIN_STOPPED"
      exit 0
    elif [[ "$*" == *"DALTON_DRAIN_RESTARTING"* ]]; then
      echo "DALTON_DRAIN_RESTARTING"
      exit 0
    elif [[ "$*" == *"alembic_version_dalton"* ]]; then
      echo "d040"
      exit 0
    elif [[ "$*" == *"alembic_version"* ]]; then
      echo "146"
      exit 0
    elif [[ "$*" == *"conversation_threads"* ]]; then
      echo "0"
      exit 0
    elif [[ "$*" == *"alembic.ini current"* ]]; then
      echo "d040 (head)"
      exit 0
    elif [[ "$*" == *"crawler:8100/health"* ]]; then
      echo "crawler health 200"
      exit 0
    fi
    ;;
  compose)
    if [[ "$*" == *"config --services"* ]]; then
      echo "backend"
      echo "crawler"
      exit 0
    elif [[ "$*" == *"config --format json"* ]]; then
      echo '{{"name":"dalton-langalpha","services":{{"backend":{{"image":"dalton-langalpha-backend:latest"}},"crawler":{{"image":"dalton-langalpha-backend"}},"edge":{{"volumes":["./web/releases:/srv-releases:ro"]}}}}}}'
      exit 0
    elif [ "${{2:-}}" = "config" ] || [[ "$*" == *" config"* ]]; then
      echo "name: dalton-langalpha"
      echo "services:"
      echo "  backend:"
      echo "    image: dalton-langalpha-backend:latest"
      echo "  crawler:"
      echo "    image: dalton-langalpha-backend"
      echo "  edge:"
      echo "    volumes:"
      echo "      - ./web/releases:/srv-releases:ro"
      exit 0
    elif [ "${{2:-}}" = "up" ] || [[ "$*" == *" up "* ]]; then
      exit 0
    fi
    ;;
esac
exit 0
""",
        encoding="utf-8",
    )

    (fake_bin / "curl").write_text(
        f"""#!/bin/bash
set -euo pipefail
echo "$*" >> "{curl_argv_trace}"
has_write_code=0
if [[ "$*" == *"%{{http_code}}"* ]]; then
  has_write_code=1
fi
if [[ "$*" == *":8952/admin/undrain"* ]]; then
  hdr="$(cat)"
  if [ "$hdr" != "Authorization: Bearer {expected_daemon_token}" ]; then
    echo "curl:host_task_daemon_undrain:401" >> "{events_trace}"
    if [ "$has_write_code" = "1" ]; then
      printf '{{"ok":false,"error":"Unauthorized"}}\\n401\\n'
      exit 0
    fi
    exit 22
  fi
  echo "curl:host_task_daemon_undrain_post" >> "{events_trace}"
  body='{{"ok":true,"status":"active","draining":false,"owner_lock_held":true,"active_runs":0}}'
  if [ "$has_write_code" = "1" ]; then
    printf '%s\\n200\\n' "$body"
  else
    printf '%s\\n' "$body"
  fi
  exit 0
fi
if [[ "$*" == *":8952/admin/drain"* ]]; then
  hdr="$(cat)"
  if [ "{drain_mode}" = "curl_fail" ]; then
    echo "curl:host_task_daemon_drain_curl_fail" >> "{events_trace}"
    exit 28
  fi
  if [ "{drain_mode}" = "401" ] || [ "$hdr" != "Authorization: Bearer {expected_daemon_token}" ]; then
    echo "curl:host_task_daemon_drain:401" >> "{events_trace}"
    if [ "$has_write_code" = "1" ]; then
      printf '{{"ok":false,"error":"Unauthorized"}}\\n401\\n'
      exit 0
    fi
    exit 22
  fi
  if [ "{drain_mode}" = "403" ]; then
    echo "curl:host_task_daemon_drain:403" >> "{events_trace}"
    if [ "$has_write_code" = "1" ]; then
      printf '{{"ok":false,"error":"Forbidden"}}\\n403\\n'
      exit 0
    fi
    exit 22
  fi
  echo "curl:host_task_daemon_drain_post" >> "{events_trace}"
  if [ "{drain_mode}" = "409" ]; then
    body='{{"ok":false,"status":"drain_timeout","error":"drain_timeout","timed_out":true,"draining":true,"active_runs":1}}'
    if [ "$has_write_code" = "1" ]; then
      printf '%s\\n409\\n' "$body"
      exit 0
    fi
    exit 22
  fi
  body='{{"ok":true,"status":"drained","draining":true,"active_runs":0,"active_pgids":[],"ready_to_release_lock":true}}'
  if [ "$has_write_code" = "1" ]; then
    printf '%s\\n200\\n' "$body"
  else
    printf '%s\\n' "$body"
  fi
  exit 0
fi
if [[ "$*" == *":8952/healthz"* ]]; then
  hc=$(( $(cat "{daemon_hz_count}") + 1 ))
  echo "$hc" > "{daemon_hz_count}"
  if [ -f "{reverted_flag}" ]; then
    echo "curl:host_task_daemon_healthz_revert:#${{hc}}" >> "{events_trace}"
    cat "{rev_healthz_file}"
  else
    echo "curl:host_task_daemon_healthz:#${{hc}}" >> "{events_trace}"
    cat "{fwd_healthz_file}"
  fi
  exit 0
fi
if [[ "$*" == *":8960/admin/drain"* ]]; then
  echo "curl:bridge_drain" >> "{events_trace}"
  if [[ "$*" == *'"drain":false'* ]]; then
    body='{{"ok":true,"draining":false,"inflight":0,"queued":0,"ingest_inflight":0}}'
  else
    body='{{"ok":true,"draining":true,"inflight":0,"queued":0,"ingest_inflight":0}}'
  fi
  if [ "$has_write_code" = "1" ]; then
    printf '%s\\n200\\n' "$body"
  else
    printf '%s\\n' "$body"
  fi
  exit 0
fi
if [[ "$*" == *":8960/healthz"* ]]; then
  echo "curl:bridge_healthz" >> "{events_trace}"
  echo '{{"ok":true,"draining":false,"server_version":"test-bridge-1"}}'
  exit 0
fi
if [[ "$*" == *":8088/__edge_health"* ]]; then
  if [ "$has_write_code" = "1" ]; then
    printf 'dalton-edge-ok releases-v1\\n200\\n'
  else
    echo 'dalton-edge-ok releases-v1'
  fi
  exit 0
fi
if [[ "$*" == *":8000/health"* ]]; then
  echo "200"
  exit 0
fi
echo '{{"ok":true}}'
exit 0
""",
        encoding="utf-8",
    )

    (fake_bin / "uv").write_text(
        f"""#!/bin/bash
echo "uv:$*" >> "{events_trace}"
if [ "{1 if revert_uv_sync_fail else 0}" = "1" ] && [ -f "{reverted_flag}" ]; then
  echo "uv:revert_fail" >> "{events_trace}"
  exit 1
fi
if [ "{1 if forward_uv_sync_fail else 0}" = "1" ] && [ ! -f "{reverted_flag}" ]; then
  echo "uv:forward_fail" >> "{events_trace}"
  exit 1
fi
exit 0
""",
        encoding="utf-8",
    )
    (fake_bin / "pnpm").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    (fake_bin / "sleep").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    for name in ("date", "git", "launchctl", "docker", "curl", "uv", "pnpm", "sleep"):
        (fake_bin / name).chmod(0o755)

    return {
        "repo": repo,
        "v1": v1,
        "v2": v2,
        "fake_bin": fake_bin,
        "backup_log": backup_log,
        "basebackup_log": basebackup_log,
        "incr_script": incr_script,
        "daemon_env_file": daemon_env_file,
        "events_trace": events_trace,
        "curl_argv_trace": curl_argv_trace,
        "launchctl_argv_trace": launchctl_argv_trace,
        "self_test_trace": self_test_trace,
    }


def _run_deploy(
    env_info: dict[str, Any],
    *,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    repo: Path = env_info["repo"]
    fake_bin: Path = env_info["fake_bin"]
    script = f"""
set -uo pipefail
DALTON_DEPLOY_LIB_ONLY=1
source "{repo}/scripts/dalton/ops/prod/deploy_main.sh"
run_deploy_main --local-build --bridge
"""
    run_env = {
        "PATH": f"{fake_bin}:/bin:/usr/bin",
        "HOME": str(repo.parent),
        "DALTON_REPO_ROOT": str(repo),
        "DALTON_PG_BACKUP_LOG": str(env_info["backup_log"]),
        "DALTON_PG_BASEBACKUP_LOG": str(env_info["basebackup_log"]),
        "DALTON_PG_BASEBACKUP_DETAIL_LOG": str(repo.parent / "pg-basebackup-detail.log"),
        "DALTON_PG_INCREMENTAL_BACKUP_SCRIPT": str(env_info["incr_script"]),
        "DALTON_ALEMBIC_QUERY_RETRY_DELAY_S": "0",
        "DALTON_HOST_TASK_DAEMON_ENV_FILE": str(env_info["daemon_env_file"]),
        "DALTON_HOST_TASK_DAEMON_DRAIN_TIMEOUT": "4",
        "DALTON_HOST_TASK_DAEMON_WAIT_TIMEOUT": "4",
        "DALTON_HOST_TASK_DAEMON_POLL_INTERVAL": "1",
        "DALTON_BRIDGE_POLL_INTERVAL": "0",
    }
    if extra_env:
        run_env.update(extra_env)
    return subprocess.run(
        ["bash", "-c", script],
        env=run_env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_bridge_deploy_skips_host_task_daemon_when_not_loaded(tmp_path: Path) -> None:
    env_info = _setup_host_task_daemon_deploy_env(tmp_path, daemon_loaded=False)
    res = _run_deploy(env_info)
    assert res.returncode == 0, res.stdout + res.stderr

    events = env_info["events_trace"].read_text(encoding="utf-8").splitlines()
    assert "self_test:host_task_daemon" not in events
    assert not any("host_task_daemon" in ev or "host-task-daemon" in ev for ev in events), events

    curl_argvs = env_info["curl_argv_trace"].read_text(encoding="utf-8")
    assert ":8952" not in curl_argvs
    launchctl_argvs = env_info["launchctl_argv_trace"].read_text(encoding="utf-8")
    assert "kickstart -k" in launchctl_argvs and "com.dalton.researchdata-bridge" in launchctl_argvs
    assert "kickstart" not in "\n".join(
        line for line in launchctl_argvs.splitlines() if "com.dalton.host-task-daemon" in line
    )

    assert "host-task-daemon (com.dalton.host-task-daemon) is not loaded in launchd" in res.stdout
    assert "host_task_daemon_touched=0" in res.stdout
    assert "host_task_daemon_skipped=0" in res.stdout


def test_bridge_deploy_skips_legacy_bridge_with_notice_when_not_loaded(tmp_path: Path) -> None:
    env_info = _setup_host_task_daemon_deploy_env(tmp_path, daemon_loaded=True, bridge_loaded=False)
    res = _run_deploy(env_info)
    assert res.returncode == 0, res.stdout + res.stderr

    events = env_info["events_trace"].read_text(encoding="utf-8").splitlines()
    assert "self_test:bridge" not in events
    assert not any(ev.startswith("launchctl:kickstart:bridge") for ev in events), events
    assert "launchctl:kickstart:host-task-daemon:#1" in events
    assert ":8960" not in env_info["curl_argv_trace"].read_text(encoding="utf-8")
    assert "skipping its pre-deploy self-test" in res.stdout
    assert "NOTE: --bridge: 旧研究数据桥 com.dalton.researchdata-bridge 未在 launchd 加载" in res.stdout
    assert "bridge_touched=0" in res.stdout
    assert "host_task_daemon_touched=1" in res.stdout


def test_bridge_deploy_uv_sync_failure_warns_when_no_host_service_loaded(tmp_path: Path) -> None:
    env_info = _setup_host_task_daemon_deploy_env(
        tmp_path, daemon_loaded=False, bridge_loaded=False, forward_uv_sync_fail=True
    )
    res = _run_deploy(env_info)
    assert res.returncode == 0, res.stdout + res.stderr
    events = env_info["events_trace"].read_text(encoding="utf-8").splitlines()
    assert "uv:forward_fail" in events
    assert "WARN: host venv sync failed (host jobs may break)" in res.stdout
    assert "host venv sync failed (exit=1): reverting" not in res.stderr


def test_bridge_deploy_uv_sync_failure_reverts_when_bridge_loaded(tmp_path: Path) -> None:
    env_info = _setup_host_task_daemon_deploy_env(
        tmp_path, daemon_loaded=False, bridge_loaded=True, forward_uv_sync_fail=True
    )
    res = _run_deploy(env_info)
    assert res.returncode == 1, res.stdout + res.stderr
    assert "ERROR: host venv sync failed (exit=1): reverting (backend not restarted)" in res.stderr
    events = env_info["events_trace"].read_text(encoding="utf-8").splitlines()
    assert not any(ev.startswith("launchctl:kickstart:bridge") for ev in events), events


def test_bridge_deploy_loaded_order_plist_env_file_and_token_never_in_argv(tmp_path: Path) -> None:
    custom_env_file = tmp_path / "custom-daemon.env"
    custom_env_file.write_text(f'DALTON_HOST_TASK_ADMIN_TOKEN="{_TEST_DAEMON_TOKEN}"\n', encoding="utf-8")
    env_info = _setup_host_task_daemon_deploy_env(
        tmp_path,
        daemon_loaded=True,
        daemon_env_content='DALTON_HOST_TASK_ADMIN_TOKEN="wrong-default-token-unused"\n',
        plist_env_file=custom_env_file,
        expected_daemon_token=_TEST_DAEMON_TOKEN,
    )
    res = _run_deploy(env_info)
    assert res.returncode == 0, res.stdout + res.stderr

    events = env_info["events_trace"].read_text(encoding="utf-8").splitlines()
    idx_self_test = events.index("self_test:host_task_daemon")
    idx_bridge_ks = events.index("launchctl:kickstart:bridge:#1")
    idx_drain = events.index("curl:host_task_daemon_drain_post")
    idx_daemon_ks = events.index("launchctl:kickstart:host-task-daemon:#1")
    idx_healthz = events.index("curl:host_task_daemon_healthz:#1")
    assert idx_self_test < idx_bridge_ks < idx_drain < idx_daemon_ks < idx_healthz, events

    self_test_log = env_info["self_test_trace"].read_text(encoding="utf-8")
    assert "--self-test" in self_test_log
    assert "--env-file" in self_test_log
    assert str(custom_env_file) in self_test_log
    assert "dont_write=True" in self_test_log

    for trace_path in (
        env_info["curl_argv_trace"],
        env_info["launchctl_argv_trace"],
        env_info["self_test_trace"],
        env_info["events_trace"],
    ):
        assert _TEST_DAEMON_TOKEN not in trace_path.read_text(encoding="utf-8")
    assert _TEST_DAEMON_TOKEN not in res.stdout
    assert _TEST_DAEMON_TOKEN not in res.stderr
    assert "host_task_daemon_touched=1" in res.stdout
    assert "host_task_daemon_skipped=0" in res.stdout


def test_bridge_deploy_drain_falls_back_to_bridge_admin_token(tmp_path: Path) -> None:
    env_info = _setup_host_task_daemon_deploy_env(
        tmp_path,
        daemon_loaded=True,
        daemon_env_content=(
            'DALTON_HOST_TASK_ADMIN_TOKEN=""\n'
            f"export DALTON_BRIDGE_ADMIN_TOKEN='{_TEST_FALLBACK_TOKEN}'\n"
        ),
        expected_daemon_token=_TEST_FALLBACK_TOKEN,
    )
    res = _run_deploy(env_info)
    assert res.returncode == 0, res.stdout + res.stderr

    events = env_info["events_trace"].read_text(encoding="utf-8").splitlines()
    assert "curl:host_task_daemon_drain_post" in events
    assert events.index("curl:host_task_daemon_drain_post") < events.index(
        "launchctl:kickstart:host-task-daemon:#1"
    )
    for trace_path in (
        env_info["curl_argv_trace"],
        env_info["launchctl_argv_trace"],
        env_info["events_trace"],
    ):
        assert _TEST_FALLBACK_TOKEN not in trace_path.read_text(encoding="utf-8")
    assert _TEST_FALLBACK_TOKEN not in res.stdout
    assert _TEST_FALLBACK_TOKEN not in res.stderr


def test_bridge_deploy_invalid_timeouts_warn_and_use_defaults(tmp_path: Path) -> None:
    env_info = _setup_host_task_daemon_deploy_env(tmp_path, daemon_loaded=True)
    res = _run_deploy(
        env_info,
        extra_env={
            "DALTON_HOST_TASK_DAEMON_DRAIN_TIMEOUT": "0",
            "DALTON_HOST_TASK_DAEMON_WAIT_TIMEOUT": "abc",
            "DALTON_HOST_TASK_DAEMON_POLL_INTERVAL": "-2",
        },
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "WARN: invalid HOST_TASK_DAEMON_DRAIN_TIMEOUT='0'; using default 60" in res.stderr
    assert "WARN: invalid HOST_TASK_DAEMON_WAIT_TIMEOUT='abc'; using default 30" in res.stderr
    assert "WARN: invalid HOST_TASK_DAEMON_POLL_INTERVAL='-2'; using default 1" in res.stderr
    assert '{"timeout":60}' in env_info["curl_argv_trace"].read_text(encoding="utf-8")


def test_bridge_deploy_aborts_on_host_task_daemon_self_test_failure_and_redacts_secrets(
    tmp_path: Path,
) -> None:
    env_info = _setup_host_task_daemon_deploy_env(
        tmp_path,
        daemon_loaded=True,
        daemon_self_test_fail=True,
        daemon_self_test_leak_token=_TEST_DAEMON_TOKEN,
    )
    res = _run_deploy(env_info)
    assert res.returncode != 0
    assert "host-task-daemon pre-deploy self-test failed" in res.stderr
    assert "[REDACTED]" in res.stderr
    assert _TEST_DAEMON_TOKEN not in res.stderr
    assert _TEST_DAEMON_TOKEN not in res.stdout

    head = subprocess.check_output(["git", "-C", str(env_info["repo"]), "rev-parse", "HEAD"], text=True).strip()
    assert head == env_info["v1"]

    events = env_info["events_trace"].read_text(encoding="utf-8").splitlines()
    assert "self_test:host_task_daemon" in events
    assert not any(ev.startswith("launchctl:kickstart:") for ev in events), events
    assert not any("host_task_daemon_drain" in ev for ev in events), events
    assert "host_task_daemon_touched=0" in res.stdout


def test_bridge_deploy_drain_409_undrains_skips_and_continues(tmp_path: Path) -> None:
    env_info = _setup_host_task_daemon_deploy_env(
        tmp_path,
        daemon_loaded=True,
        drain_mode="409",
    )
    res = _run_deploy(env_info)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "WARN: 宿主数据任务守护进程有任务在跑，本次不重启，仍运行旧代码" in res.stdout

    # Code moved forward to v2 (no revert!)
    head = subprocess.check_output(["git", "-C", str(env_info["repo"]), "rev-parse", "HEAD"], text=True).strip()
    assert head == env_info["v2"]

    events = env_info["events_trace"].read_text(encoding="utf-8").splitlines()
    assert "curl:host_task_daemon_drain_post" in events
    assert "curl:host_task_daemon_undrain_post" in events
    assert events.index("curl:host_task_daemon_drain_post") < events.index(
        "curl:host_task_daemon_undrain_post"
    )
    assert not any("launchctl:kickstart:host-task-daemon" in ev for ev in events), events
    assert "git:reset" not in events
    assert "host_task_daemon_touched=0, host_task_daemon_skipped=1" in res.stdout

    for trace_path in (
        env_info["curl_argv_trace"],
        env_info["launchctl_argv_trace"],
        env_info["events_trace"],
    ):
        assert _TEST_DAEMON_TOKEN not in trace_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("drain_mode", ["401", "403", "curl_fail"])
def test_bridge_deploy_drain_401_403_and_curl_failure_undrains_skips_and_continues(
    tmp_path: Path,
    drain_mode: str,
) -> None:
    env_info = _setup_host_task_daemon_deploy_env(
        tmp_path,
        daemon_loaded=True,
        drain_mode=drain_mode,
    )
    res = _run_deploy(env_info)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "WARN: 宿主数据任务守护进程有任务在跑，本次不重启，仍运行旧代码" in res.stdout

    head = subprocess.check_output(["git", "-C", str(env_info["repo"]), "rev-parse", "HEAD"], text=True).strip()
    assert head == env_info["v2"]

    events = env_info["events_trace"].read_text(encoding="utf-8").splitlines()
    if drain_mode in ("401", "403"):
        # The drain request was refused, so nothing was drained: no undrain, no failure flag.
        assert "curl:host_task_daemon_undrain_post" not in events
        assert "skipping undrain" in res.stderr
        assert "host-task-daemon undrain did not confirm active state" not in res.stderr
    else:
        assert "curl:host_task_daemon_undrain_post" in events
    assert not any("launchctl:kickstart:host-task-daemon" in ev for ev in events), events
    assert "git:reset" not in events
    assert "host_task_daemon_touched=0, host_task_daemon_skipped=1" in res.stdout
    assert _TEST_DAEMON_TOKEN not in env_info["curl_argv_trace"].read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "bad_healthz",
    [
        {"ok": False, "owner_lock_held": True, "draining": False, "fence_lost": False},
        {"ok": True, "owner_lock_held": False, "draining": False, "fence_lost": False},
        {"ok": True, "owner_lock_held": True, "draining": True, "fence_lost": False},
        {"ok": True, "owner_lock_held": True, "draining": False, "fence_lost": True},
    ],
)
def test_bridge_deploy_reverts_when_host_task_daemon_healthz_unhealthy(
    tmp_path: Path,
    bad_healthz: dict[str, Any],
) -> None:
    env_info = _setup_host_task_daemon_deploy_env(
        tmp_path,
        daemon_loaded=True,
        forward_healthz=bad_healthz,
    )
    res = _run_deploy(env_info)
    assert res.returncode != 0
    assert "host-task-daemon health check failed: reverting" in res.stderr

    head = subprocess.check_output(["git", "-C", str(env_info["repo"]), "rev-parse", "HEAD"], text=True).strip()
    assert head == env_info["v1"]

    events = env_info["events_trace"].read_text(encoding="utf-8").splitlines()
    idx_reset = events.index("git:reset")
    idx_rev_ks = events.index("launchctl:kickstart:host-task-daemon:#2")
    assert idx_reset < idx_rev_ks, events
    assert any(ev.startswith("curl:host_task_daemon_healthz_revert:") for ev in events), events

    assert "POST-REVERT CHECK: host-task-daemon health OK" in res.stdout
    assert "host_task_daemon_touched=1" in res.stdout


def test_bridge_deploy_revert_reports_failed_when_post_revert_daemon_healthz_fails(
    tmp_path: Path,
) -> None:
    bad = {"ok": True, "owner_lock_held": False, "draining": False, "fence_lost": False}
    env_info = _setup_host_task_daemon_deploy_env(
        tmp_path,
        daemon_loaded=True,
        forward_healthz=bad,
        revert_healthz=bad,
    )
    res = _run_deploy(env_info)
    assert res.returncode != 0
    assert "POST-REVERT CHECK: host-task-daemon health FAILED" in res.stdout
    assert "POST-REVERT REPORT: FAILED" in res.stdout
    assert "host_task_daemon_health" in res.stdout


def test_bridge_deploy_revert_skips_daemon_kickstart_when_uv_sync_fails(
    tmp_path: Path,
) -> None:
    bad = {"ok": True, "owner_lock_held": False, "draining": False, "fence_lost": False}
    env_info = _setup_host_task_daemon_deploy_env(
        tmp_path,
        daemon_loaded=True,
        forward_healthz=bad,
        revert_uv_sync_fail=True,
    )
    res = _run_deploy(env_info)
    assert res.returncode != 0

    events = env_info["events_trace"].read_text(encoding="utf-8").splitlines()
    assert "uv:revert_fail" in events
    assert "launchctl:kickstart:host-task-daemon:#1" in events
    assert "launchctl:kickstart:host-task-daemon:#2" not in events, events
    assert "skipping host-task-daemon revert restart because host .venv re-sync failed" in res.stdout
    assert "host_task_daemon_revert_skipped_uv_sync" in res.stdout
    assert "com.dalton.host-task-daemon" in res.stdout


def test_bridge_deploy_migration_blocked_auto_revert_undrains_and_prints_manual_cmd(
    tmp_path: Path,
) -> None:
    # Case A: drain succeeded, forward kickstart failed (HOST_TASK_DAEMON_DRAINED=1, RESTARTED=0)
    # -> migration-blocked revert must call POST /admin/undrain and print daemon kickstart command.
    case_a = tmp_path / "case_a"
    case_a.mkdir()
    env_a = _setup_host_task_daemon_deploy_env(
        case_a,
        daemon_loaded=True,
        daemon_kickstart_fail=True,
        with_migration_change=True,
    )
    res_a = _run_deploy(env_a)
    assert res_a.returncode != 0
    assert "AUTO-REVERT ABORTED" in res_a.stdout
    assert "launchctl kickstart -k gui/$(id -u)/com.dalton.host-task-daemon" in res_a.stdout
    head_a = subprocess.check_output(["git", "-C", str(env_a["repo"]), "rev-parse", "HEAD"], text=True).strip()
    assert head_a == env_a["v2"]
    events_a = env_a["events_trace"].read_text(encoding="utf-8").splitlines()
    assert "curl:host_task_daemon_drain_post" in events_a
    assert "curl:host_task_daemon_undrain_post" in events_a
    assert "git:reset" not in events_a
    assert "launchctl:kickstart:host-task-daemon:#2" not in events_a

    # Case B: drain + forward kickstart succeeded, healthz failed -> migration-blocked revert
    # does NOT undrain (already restarted) and prints daemon kickstart command.
    case_b = tmp_path / "case_b"
    case_b.mkdir()
    env_b = _setup_host_task_daemon_deploy_env(
        case_b,
        daemon_loaded=True,
        forward_healthz={"ok": False, "owner_lock_held": False, "draining": False, "fence_lost": False},
        with_migration_change=True,
    )
    res_b = _run_deploy(env_b)
    assert res_b.returncode != 0
    assert "AUTO-REVERT ABORTED" in res_b.stdout
    assert "launchctl kickstart -k gui/$(id -u)/com.dalton.host-task-daemon" in res_b.stdout
    events_b = env_b["events_trace"].read_text(encoding="utf-8").splitlines()
    assert "curl:host_task_daemon_undrain_post" not in events_b
    assert "git:reset" not in events_b


def _make_http_response(status: int, payload: dict[str, Any]) -> Any:
    raw = json.dumps(payload).encode("utf-8")
    resp = create_autospec(http.client.HTTPResponse, instance=True)
    resp.status = status
    resp.headers = {}
    resp.read.return_value = raw
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = None
    return resp


def _run_check_bridge_embedded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    daemon_loaded: bool,
    daemon_healthz: dict[str, Any] | None = None,
    daemon_port_env: str | None = None,
    bridge_loaded: bool = True,
) -> list[str]:
    sh_text = _CHECK_BRIDGE_SCRIPT.read_text(encoding="utf-8")
    match = re.search(r"<<'PY'\n(.*?)\nPY\s*$", sh_text, re.DOTALL)
    assert match is not None
    py_code = match.group(1)

    case_dir = tmp_path / "repo"
    case_dir.mkdir(exist_ok=True)
    (case_dir / ".env").write_text(
        "APP_ENV=dalton\n"
        "DALTON_BATCH4_CONNECTORS_ENABLED=true\n"
        "DALTON_BRIDGE_MCP_MODE=forward_migrated\n"
        "DALTON_RESEARCH_HOST_URL=http://127.0.0.1:8951\n",
        encoding="utf-8",
    )
    bridge_env = tmp_path / "bridge.env"
    bridge_env.write_text(
        "DALTON_BRIDGE_TOKEN=test-b-tok\n"
        "DALTON_BRIDGE_ADMIN_TOKEN=test-b-adm\n",
        encoding="utf-8",
    )
    host_env = tmp_path / "host.env"
    host_env.write_text(
        "DALTON_RESEARCH_HOST_TOKEN=test-rh-tok\n"
        "DALTON_RESEARCH_ADMIN_TOKEN=test-rh-adm\n",
        encoding="utf-8",
    )

    if daemon_port_env is not None:
        monkeypatch.setenv("DALTON_HOST_TASK_DAEMON_PORT", daemon_port_env)
    else:
        monkeypatch.delenv("DALTON_HOST_TASK_DAEMON_PORT", raising=False)
    monkeypatch.delenv("DALTON_RESEARCH_HOST_URL", raising=False)
    monkeypatch.delenv("DALTON_BATCH4_CONNECTORS_ENABLED", raising=False)
    monkeypatch.delenv("DALTON_BRIDGE_MCP_MODE", raising=False)

    fake_lctl_bin = tmp_path / "fake_launchctl_bin"
    fake_lctl_bin.mkdir(exist_ok=True)
    fake_lctl = fake_lctl_bin / "launchctl"
    fake_lctl.write_text(
        f"#!/bin/sh\ncase \"$*\" in *com.dalton.researchdata-bridge*) exit {0 if bridge_loaded else 113};; esac\n"
        f"exit {0 if daemon_loaded else 113}\n",
        encoding="utf-8",
    )
    fake_lctl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_lctl_bin}:{os.environ.get('PATH', '')}")

    seen_urls: list[str] = []
    eff_daemon_healthz = (
        daemon_healthz
        if daemon_healthz is not None
        else {
            "ok": True,
            "owner_lock_held": True,
            "draining": False,
            "fence_lost": False,
            "active_runs": 0,
        }
    )

    def _urlopen_side_effect(req: Any, timeout: float = 10.0) -> Any:
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        seen_urls.append(url)
        if url.endswith("/mcp/invalid-token-probe"):
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, BytesIO(b'{"error":"Unauthorized"}'))
        if url == "http://127.0.0.1:8960/healthz":
            return _make_http_response(200, {"ok": True, "server_version": "test", "mcp_mode": "forward_migrated"})
        if url == "http://127.0.0.1:8951/healthz":
            return _make_http_response(200, {"ok": True, "draining": False})
        if url == "http://127.0.0.1:8952/healthz":
            return _make_http_response(200, eff_daemon_healthz)
        if url.endswith(("/ingest/wiki", "/ingest/sales-notes", "/wiki/ingest", "/sales-notes/ingest")):
            return _make_http_response(200, {"ok": True, "status": "preview", "dry_run": True})
        body = json.loads((req.data or b"{}").decode("utf-8"))
        if body.get("method") == "tools/list":
            return _make_http_response(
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
            payload = {"ok": False, "error_code": "route_migrated"}
        elif url.endswith("/mcp/guidepoint"):
            payload = {
                "ok": True,
                "status": "ok",
                "_sources": [{"document_id": "gp:1", "identity": "expert", "publisher": "Guidepoint"}],
            }
        else:
            payload = {
                "ok": True,
                "status": "ok",
                "_sources": [{"document_id": "doc:1", "identity": "internal_note", "publisher": "Host"}],
            }
        return _make_http_response(
            200,
            {
                "jsonrpc": "2.0",
                "id": body.get("id", 1),
                "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
            },
        )

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        create_autospec(urllib.request.urlopen, side_effect=_urlopen_side_effect),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["check_bridge.sh", str(bridge_env), str(host_env), str(case_dir), "forward-migrated"],
    )
    exec(compile(py_code, str(_CHECK_BRIDGE_SCRIPT), "exec"), {"__name__": "__main__"})
    return seen_urls


def test_check_bridge_sh_skips_host_task_daemon_when_unloaded_even_with_invalid_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen_urls = _run_check_bridge_embedded(
        tmp_path,
        monkeypatch,
        daemon_loaded=False,
        daemon_port_env="not-a-valid-port",
    )
    assert "http://127.0.0.1:8952/healthz" not in seen_urls
    out = capsys.readouterr().out
    assert "com.dalton.host-task-daemon is not loaded in launchd; skipping host-task-daemon /healthz check" in out


def test_check_bridge_sh_skips_legacy_bridge_when_unloaded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DALTON_BRIDGE_PORT", "abc")  # leftover invalid value must not matter when unloaded
    seen_urls = _run_check_bridge_embedded(tmp_path, monkeypatch, daemon_loaded=True, bridge_loaded=False)
    assert not any(":8960/" in u for u in seen_urls)
    assert "http://127.0.0.1:8951/healthz" in seen_urls
    assert "http://127.0.0.1:8952/healthz" in seen_urls
    assert any(u.startswith("http://127.0.0.1:8951/mcp/") for u in seen_urls)
    out = capsys.readouterr().out
    assert "com.dalton.researchdata-bridge is not loaded in launchd; skipping legacy bridge checks" in out
    assert "ALL RESEARCH-HOST CHECKS PASSED (legacy bridge not loaded, skipped)" in out


def test_check_bridge_sh_probes_host_task_daemon_when_loaded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen_urls = _run_check_bridge_embedded(tmp_path, monkeypatch, daemon_loaded=True)
    assert "http://127.0.0.1:8952/healthz" in seen_urls
    out = capsys.readouterr().out
    assert "[0a-daemon] GET http://127.0.0.1:8952/healthz OK:" in out


@pytest.mark.parametrize(
    "bad_healthz",
    [
        {"ok": False, "owner_lock_held": True, "draining": False, "fence_lost": False},
        {"ok": True, "owner_lock_held": False, "draining": False, "fence_lost": False},
        {"ok": True, "owner_lock_held": True, "draining": True, "fence_lost": False},
        {"ok": True, "owner_lock_held": True, "draining": False, "fence_lost": True},
    ],
)
def test_check_bridge_sh_fails_when_loaded_host_task_daemon_unhealthy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_healthz: dict[str, Any],
) -> None:
    with pytest.raises(AssertionError, match="host-task-daemon healthz"):
        _run_check_bridge_embedded(
            tmp_path,
            monkeypatch,
            daemon_loaded=True,
            daemon_healthz=bad_healthz,
        )
