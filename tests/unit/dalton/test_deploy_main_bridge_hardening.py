"""Unit tests for deploy_main.sh research-host & researchdata-bridge hardening:
- pre-deploy offline -B --self-test for bridge (always) and research-host (with --bridge when loaded,
  loading host_connectors from production plist parameters without writing __pycache__)
- reading interpreter, PYTHONPATH, and WorkingDirectory from LaunchAgent plists (with defaults)
- secret redaction from actual resolved env files (--env-file, --repo-env-file, DALTON_BRIDGE_ENV_FILE,
  DALTON_REPO_ENV_FILE) including bare-token-only failure output & last-20-lines truncation
- strict host .venv sync failure handling (revert without restarting backend)
- --bridge restart ordering: research-host drain/kickstart/healthz -> bridge kickstart/healthz -> backend health
- research-host drain vs restart state split: pre-restart failures (drain timeout, migration-protected
  revert abort, SIGTERM/SIGINT) restore drain=false and verify /healthz without kickstart -k
- admin token resolution reusing research-host dotenv parsing & precedence (plist --env-file,
  quotes, trailing comments, stdin-only curl auth, HTTP 401 handling)
- research-host /healthz Guidepoint owner_lock_held + non-standby check when target_owner=research_host_8951
- researchdata-bridge cold-start health timeout (>=20s/request, >=90s total) & slow-start recovery
- revert path skips research-host/bridge kickstart when old .venv sync fails, recording skipped
  restarts in failed_steps and manual recovery instructions
- --self-test CLI flags offline behavior with host_connectors (using create_autospec)
"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import create_autospec

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEPLOY_SCRIPT = _REPO_ROOT / "scripts/dalton/ops/prod/deploy_main.sh"

_TEST_ADMIN_TOKEN = "rh-admin-secret-9f8e7d6c5b4a3210"
_TEST_HOST_TOKEN = "rh-mcp-secret-1122334455667788"
_TEST_BRIDGE_TOKEN = "br-mcp-secret-aabbccddeeff9900"
_TEST_BRIDGE_ADMIN_TOKEN = "br-admin-secret-0011223344556677"
_TEST_REPO_SERVICE_TOKEN = "repo-svc-secret-5566778899aabbcc"


def _write_plist(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        plistlib.dump(payload, fh)


def _setup_bridge_deploy_env(
    tmp_path: Path,
    *,
    research_host_loaded: bool = True,
    with_plists: bool = True,
    uv_sync_fail: bool = False,
    revert_uv_sync_fail: bool = False,
    bridge_self_test_fail: bool = False,
    bridge_self_test_lines: int = 30,
    research_host_self_test_fail: bool = False,
    drain_polls_before_zero: int = 1,
    drain_timeout: bool = False,
    drain_return_401: bool = False,
    send_signal_on_drain_poll: str = "",
    backend_health_fail: bool = False,
    revert_host_kickstart_fail: bool = False,
    revert_bridge_health_fail: bool = False,
    with_migration_change: bool = False,
    expected_admin_token: str = _TEST_ADMIN_TOKEN,
    host_env_content: str | None = None,
    alt_plist_host_env_file: Path | None = None,
    alt_plist_repo_env_file: Path | None = None,
    alt_plist_bridge_env_file: Path | None = None,
    research_host_healthz_json: str | None = None,
    handoff_target_owner: str | None = None,
    bridge_health_fail_polls: int = 0,
    bridge_clock_step_s: int = 10,
    bare_token_only_self_test_fail: bool = False,
    bare_tokens_to_emit: list[str] | None = None,
    host_kickstart_fail: bool = False,
    host_kickstart_no_pid_change: bool = False,
    host_pid_missing_after_ks_polls: int = 0,
    host_pid_missing_keep_draining: bool = False,
    busy_after_bridge: bool = False,
    wait_idle_fail_after_bridge: bool = False,
    bridge_healthz_uninitialized: bool = False,
    corrupt_handoff_journal: bool = False,
    create_host_connectors_dir: bool = False,
    corrupt_journal_on_host_ks_num: int = 0,
    research_host_healthz_after_ks_json: str | None = None,
    research_host_healthz_revert_json: str | None = None,
    compose_config_secret: str = "",
    launchctl_print_secret: str = "",
    drain_get_fail_polls_after_ks: int = 0,
    undrain_post_fail: bool = False,
    host_pid_old_then_missing_after_ks: bool = False,
    revert_host_kickstart_no_pid_change: bool = False,
    revert_host_pid_missing: bool = False,
) -> dict[str, Path | str]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)

    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.name", "Test"], check=True)

    (seed / "src/dalton/migrations/versions").mkdir(parents=True)
    (seed / "migrations/versions").mkdir(parents=True)
    (seed / "src/dalton/migrations/versions/d040_base.py").write_text(
        "revision = 'd040'\ndown_revision = None\n"
    )
    (seed / "migrations/versions/146_base.py").write_text(
        "revision = '146'\ndown_revision = None\n"
    )
    (seed / "scripts/dalton/ops/prod").mkdir(parents=True)
    (seed / "scripts/dalton/research_runtime").mkdir(parents=True)
    (seed / "scripts/dalton/research_runtime/.keep").write_text("")
    (seed / "src/dalton/research_host").mkdir(parents=True)
    (seed / "src/dalton/__init__.py").write_text("")
    (seed / "src/dalton/research_host/__init__.py").write_text("")
    (seed / "web").mkdir(parents=True)
    (seed / "web/.keep").write_text("")
    (seed / "deploy/dalton").mkdir(parents=True)
    (seed / "deploy/dalton/Caddyfile").write_text(
        ':8088 {\n  handle /__edge_health {\n    respond "dalton-edge-ok releases-v1" 200\n  }\n}\n'
    )
    (seed / "docker-compose.yml").write_text("services:\n  backend:\n    image: test\n")
    (seed / "docker-compose.dalton.yml").write_text(
        "services:\n  edge:\n    volumes:\n      - ./web/releases:/srv-releases:ro\n"
    )
    (seed / "app.py").write_text("v1\n")

    events_trace = tmp_path / "events.trace"
    uv_trace = tmp_path / "uv.trace"
    curl_argv_trace = tmp_path / "curl_argv.trace"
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
    (seed / "scripts/dalton/ops/prod/wait_backend_idle.sh").write_text(
        f"""#!/bin/bash
set -euo pipefail
echo "wait_backend_idle:called" >> "{events_trace}"
if [ -f "{tmp_path}/bridge_ready.marker" ]; then
  echo "wait_backend_idle:post_bridge" >> "{events_trace}"
  if [ "{1 if wait_idle_fail_after_bridge else 0}" = "1" ]; then
    exit 1
  fi
  echo "0" > "{tmp_path}/post_bridge_busy.state"
fi
exit 0
"""
    )
    (seed / "scripts/dalton/ops/prod/wait_backend_idle.sh").chmod(0o755)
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
"""
    )
    (seed / "scripts/dalton/check_public_edge.sh").write_text("#!/bin/bash\necho 'edge ok'\nexit 0\n")

    # v1 bridge & research-host stubs (healthy)
    bridge_v1 = f"""import os, sys
with open({str(self_test_trace)!r}, "a", encoding="utf-8") as fh:
    fh.write(f"bridge:argv={{sys.argv[1:]}}:cwd={{os.getcwd()}}:py={{sys.executable}}:pp={{os.environ.get('PYTHONPATH', '')}}:dont_write={{sys.dont_write_bytecode}}\\n")
with open({str(events_trace)!r}, "a", encoding="utf-8") as fh:
    fh.write("self_test:bridge\\n")
if "--self-test" in sys.argv:
    print("researchdata-bridge self-test ok (v1)")
    sys.exit(0)
"""
    host_v1 = f"""import os, sys
with open({str(self_test_trace)!r}, "a", encoding="utf-8") as fh:
    fh.write(f"research_host:argv={{sys.argv[1:]}}:cwd={{os.getcwd()}}:py={{sys.executable}}:pp={{os.environ.get('PYTHONPATH', '')}}:dont_write={{sys.dont_write_bytecode}}\\n")
with open({str(events_trace)!r}, "a", encoding="utf-8") as fh:
    fh.write("self_test:research_host\\n")
if "--self-test" in sys.argv:
    print("research-host self-test ok (v1)")
    sys.exit(0)
"""
    (seed / "scripts/dalton/researchdata_bridge.py").write_text(bridge_v1)
    (seed / "src/dalton/research_host/__main__.py").write_text(host_v1)

    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "v1"], check=True)
    subprocess.run(["git", "-C", str(seed), "branch", "-M", "dalton/main"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "-u", "origin", "dalton/main"], check=True)
    v1 = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "-q", "-b", "dalton/main", str(origin), str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)

    # Seed v1 frontend release
    rel_v1 = repo / "web/releases/v1-initial"
    (rel_v1 / "assets").mkdir(parents=True)
    (rel_v1 / "help").mkdir(parents=True)
    (rel_v1 / "index.html").write_text(
        '<!doctype html><div id="root">v1</div><script type="module" src="/assets/index-v1.js"></script>\n'
    )
    (rel_v1 / "version.json").write_text('{"build":"index-v1.js"}\n')
    (rel_v1 / "assets/index-v1.js").write_text('console.log("v1");\n')
    (rel_v1 / "help/index.html").write_text("<h1>Help</h1>\n")
    (rel_v1 / ".deploy-own-assets").write_text("index-v1.js\n")
    os.symlink("v1-initial", repo / "web/releases/current")

    # Repo .venv/bin/python
    (repo / ".venv/bin").mkdir(parents=True, exist_ok=True)
    (repo / ".venv/bin/python").symlink_to(sys.executable)

    # Optional ownership journal / host_connectors dir
    journal_path = repo / "var/dalton/cutover-snapshots/research-host/handoff-journal.json"
    if create_host_connectors_dir:
        (repo / "scripts/dalton/research_runtime/host_connectors").mkdir(parents=True, exist_ok=True)
        (repo / "scripts/dalton/research_runtime/host_connectors/__init__.py").write_text("")
    if corrupt_handoff_journal:
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        journal_path.write_text("{corrupt json", encoding="utf-8")
    elif handoff_target_owner is not None:
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        journal_path.write_text(json.dumps({"target_owner": handoff_target_owner}), encoding="utf-8")

    # Env files with test tokens
    cfg_dir = tmp_path / ".config/dalton"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    host_env_file = cfg_dir / "research-host.env"
    if host_env_content is not None:
        host_env_file.write_text(host_env_content, encoding="utf-8")
    else:
        host_env_file.write_text(
            f'DALTON_RESEARCH_ADMIN_TOKEN="{_TEST_ADMIN_TOKEN}"\n'
            f'DALTON_RESEARCH_HOST_TOKEN="{_TEST_HOST_TOKEN}"\n',
            encoding="utf-8",
        )
    bridge_env_file = alt_plist_bridge_env_file or (cfg_dir / "researchdata-bridge.env")
    if not bridge_env_file.exists():
        bridge_env_file.parent.mkdir(parents=True, exist_ok=True)
        bridge_env_file.write_text(
            f'DALTON_BRIDGE_TOKEN="{_TEST_BRIDGE_TOKEN}"\n'
            f'DALTON_BRIDGE_ADMIN_TOKEN="{_TEST_BRIDGE_ADMIN_TOKEN}"\n',
            encoding="utf-8",
        )
    (repo / ".env").write_text("DALTON_HOST_PLATFORM=macos\n", encoding="utf-8")

    plist_host_env = alt_plist_host_env_file or host_env_file
    plist_repo_env = alt_plist_repo_env_file or (repo / ".env")

    # Optional LaunchAgent plists
    launch_agents_dir = tmp_path / "Library/LaunchAgents"
    if with_plists:
        _write_plist(
            launch_agents_dir / "com.dalton.researchdata-bridge.plist",
            {
                "Label": "com.dalton.researchdata-bridge",
                "ProgramArguments": [
                    str(repo / ".venv/bin/python"),
                    str(repo / "scripts/dalton/researchdata_bridge.py"),
                ],
                "WorkingDirectory": str(repo / "scripts/dalton/research_runtime"),
                "EnvironmentVariables": {
                    "PYTHONPATH": f"{repo}/src:{repo}",
                    "DALTON_BRIDGE_ENV_FILE": str(bridge_env_file),
                    "DALTON_REPO_ENV_FILE": str(plist_repo_env),
                },
            },
        )
        _write_plist(
            launch_agents_dir / "com.dalton.research-host.plist",
            {
                "Label": "com.dalton.research-host",
                "ProgramArguments": [
                    str(repo / ".venv/bin/python"),
                    "-m",
                    "src.dalton.research_host",
                    "--env-file",
                    str(plist_host_env),
                    "--repo-env-file",
                    str(plist_repo_env),
                ],
                "WorkingDirectory": str(repo),
                "EnvironmentVariables": {
                    "PYTHONPATH": f"{repo}/src:{repo}",
                    "DALTON_RESEARCH_HOST_ENV_FILE": str(plist_host_env),
                    "DALTON_REPO_ENV_FILE": str(plist_repo_env),
                },
            },
        )

    # Push v2
    (seed / "app.py").write_text("v2\n")
    if bridge_self_test_fail:
        if bare_token_only_self_test_fail:
            emit_list = bare_tokens_to_emit or [_TEST_BRIDGE_TOKEN, _TEST_REPO_SERVICE_TOKEN]
            lines_code = "\n".join(
                [
                    *(f"print('fatal-bridge-crash {tok}', file=sys.stderr)" for tok in emit_list),
                    "sys.exit(1)",
                ]
            )
        else:
            lines_code = "\n".join(
                [
                    f"for idx in range(1, {bridge_self_test_lines} + 1):",
                    f"    print(f'bridge-diag-line-{{idx}} DALTON_BRIDGE_TOKEN={_TEST_BRIDGE_TOKEN}')",
                    f"print('Bearer {_TEST_ADMIN_TOKEN} bare={_TEST_BRIDGE_TOKEN}', file=sys.stderr)",
                    "print('ImportError: No module named broken_dep', file=sys.stderr)",
                    "sys.exit(1)",
                ]
            )
        (seed / "scripts/dalton/researchdata_bridge.py").write_text(
            f"import os, sys\n"
            f"with open({str(events_trace)!r}, 'a', encoding='utf-8') as fh:\n"
            f"    fh.write('self_test:bridge\\n')\n"
            f"{lines_code}\n"
        )
    if research_host_self_test_fail:
        if bare_token_only_self_test_fail:
            emit_list = bare_tokens_to_emit or [_TEST_ADMIN_TOKEN, _TEST_HOST_TOKEN, _TEST_REPO_SERVICE_TOKEN]
            rh_fail_code = "\n".join(
                [
                    *(f"print('fatal-host-crash {tok}', file=sys.stderr)" for tok in emit_list),
                    "sys.exit(1)",
                ]
            )
        else:
            rh_fail_code = (
                f"print('DALTON_RESEARCH_ADMIN_TOKEN={_TEST_ADMIN_TOKEN}')\n"
                f"print('Authorization: Bearer {_TEST_HOST_TOKEN}', file=sys.stderr)\n"
                f"print('bare secret {_TEST_ADMIN_TOKEN}', file=sys.stderr)\n"
                f"print('ImportError: broken research_host dependency', file=sys.stderr)\n"
                f"sys.exit(1)\n"
            )
        (seed / "src/dalton/research_host/__main__.py").write_text(
            f"import os, sys\n"
            f"with open({str(events_trace)!r}, 'a', encoding='utf-8') as fh:\n"
            f"    fh.write('self_test:research_host\\n')\n"
            f"{rh_fail_code}\n"
        )
    if with_migration_change:
        (seed / "src/dalton/migrations/versions/d042_next.py").write_text(
            "revision = 'd042'\ndown_revision = 'd040'\n"
        )

    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "v2"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)
    v2 = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    real_git = shutil.which("git")
    assert real_git

    # Deterministic clock
    clock_file = tmp_path / "clock.epoch"
    clock_file.write_text("1764150000")
    ts_seq_file = tmp_path / "ts.seq"
    ts_seq_file.write_text("0")
    (fake_bin / "date").write_text(
        f"""#!/bin/bash
set -euo pipefail
if [ "${{1:-}}" = "+%s" ]; then
  cur=$(cat "{clock_file}")
  next=$((cur + {bridge_clock_step_s}))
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
elif [ "${{1:-}}" = "-j" ] || [ "${{1:-}}" = "-d" ]; then
  exec /bin/date "$@"
fi
exec /bin/date "$@"
"""
    )

    backup_log = tmp_path / "pg-backup.log"
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    backup_log.write_text(f"{now_str} ok  16G /backups/prev.dump\n")
    basebackup_log = tmp_path / "pg-basebackup.log"
    incr_script = tmp_path / "pg_incremental_backup.sh"
    full_dir = tmp_path / "pg-base/full-bridge-root"
    incr_dir = tmp_path / "pg-base/incr-bridge-deploy"
    incr_meta = tmp_path / "pg-base/meta"
    incr_script.write_text(
        f"""#!/bin/bash
set -euo pipefail
mkdir -p "{full_dir}" "{incr_dir}" "{incr_meta}"
printf '{{"PostgreSQL-Backup-Manifest-Version":2}}\\n' > "{full_dir}/backup_manifest"
_fsha="$(shasum -a 256 "{full_dir}/backup_manifest" | awk '{{print $1}}')"
printf '{{"backup_id":"full-bridge-root","kind":"full","tag":"weekly","chain_full_id":"full-bridge-root","parent_id":null,"verified":true,"manifest_sha256":"%s"}}\\n' "$_fsha" > "{incr_meta}/full-bridge-root.json"
printf '{{"PostgreSQL-Backup-Manifest-Version":2}}\\n' > "{incr_dir}/backup_manifest"
_msha="$(shasum -a 256 "{incr_dir}/backup_manifest" | awk '{{print $1}}')"
printf '{{"backup_id":"incr-bridge-deploy","kind":"incremental","tag":"deploy","chain_full_id":"full-bridge-root","parent_id":"full-bridge-root","verified":true,"manifest_sha256":"%s"}}\\n' "$_msha" > "{incr_meta}/incr-bridge-deploy.json"
echo "{now_str} ok  32.0M {incr_dir} id=incr-bridge-deploy kind=incremental tag=deploy verified=true"
""",
        encoding="utf-8",
    )
    incr_script.chmod(0o755)

    # Track forward vs revert phase via kickstart count & drain state
    host_ks_count = tmp_path / "host_ks.count"
    host_ks_count.write_text("0")
    host_pid_file = tmp_path / "host.pid"
    host_pid_file.write_text("1240")
    bridge_ks_count = tmp_path / "bridge_ks.count"
    bridge_ks_count.write_text("0")
    bridge_hz_count = tmp_path / "bridge_hz.count"
    bridge_hz_count.write_text("0")
    backend_health_count = tmp_path / "backend_health.count"
    backend_health_count.write_text("0")
    drain_poll_count = tmp_path / "drain_poll.count"
    drain_poll_count.write_text("0")
    drain_state_file = tmp_path / "host_draining.state"
    drain_state_file.write_text("0")
    host_pid_poll_count = tmp_path / "host_pid_poll.count"
    host_pid_poll_count.write_text("0")
    post_bridge_busy_file = tmp_path / "post_bridge_busy.state"
    post_bridge_busy_file.write_text("1" if busy_after_bridge else "0")

    (fake_bin / "git").write_text(
        f"""#!/bin/bash
set -euo pipefail
if [ "${{1:-}}" = "reset" ]; then
  echo "git:reset" >> "{events_trace}"
fi
exec "{real_git}" "$@"
"""
    )

    (fake_bin / "launchctl").write_text(
        f"""#!/bin/bash
set -euo pipefail
case "${{1:-}}" in
  print)
    if [[ "$*" == *"com.dalton.researchdata-bridge"* ]]; then
      echo "state = running"
      exit 0
    fi
    if [[ "$*" == *"com.dalton.pg-backup"* ]]; then
      if [ -n "{launchctl_print_secret}" ]; then
        echo "environment = {{"
        echo "    PG_BACKUP_SECRET => {launchctl_print_secret}"
        echo "}}"
      fi
      echo "state = waiting"
      exit 0
    fi
    if [[ "$*" == *"com.dalton.research-host"* ]]; then
      if [ "{1 if research_host_loaded else 0}" = "1" ]; then
        if [ -n "{launchctl_print_secret}" ]; then
          echo "environment = {{"
          echo "    DALTON_RESEARCH_ADMIN_TOKEN => {expected_admin_token}"
          echo "    LAUNCHD_PRINT_SECRET => {launchctl_print_secret}"
          echo "}}"
        fi
        ks_c=$(cat "{host_ks_count}")
        if [ "$ks_c" -ge 2 ] && [ "{1 if revert_host_pid_missing else 0}" = "1" ]; then
          echo "state = spawning"
          exit 0
        fi
        if [ "$ks_c" -ge 1 ] && [ "{1 if host_pid_old_then_missing_after_ks else 0}" = "1" ]; then
          pp=$(( $(cat "{host_pid_poll_count}") + 1 ))
          echo "$pp" > "{host_pid_poll_count}"
          if [ "$pp" -eq 1 ]; then
            echo "state = running"
            echo "pid = $(cat "{host_pid_file}")"
            exit 0
          fi
          echo "state = spawning"
          exit 0
        fi
        if [ "$ks_c" -ge 1 ] && [ "{host_pid_missing_after_ks_polls}" -gt 0 ]; then
          pp=$(( $(cat "{host_pid_poll_count}") + 1 ))
          echo "$pp" > "{host_pid_poll_count}"
          if [ "$pp" -le "{host_pid_missing_after_ks_polls}" ]; then
            echo "state = spawning"
            exit 0
          fi
        fi
        echo "state = running"
        echo "pid = $(cat "{host_pid_file}")"
        exit 0
      fi
      exit 113
    fi
    exit 1
    ;;
  kickstart)
    if [[ "$*" == *"com.dalton.pg-backup"* ]]; then
      _nid_file="${{DALTON_PG_BACKUP_NEXT_ID_FILE:-$HOME/Library/Logs/.dalton-pg-backup.next-set-id}}"
      _sid="$(tr -d '[:space:]' < "$_nid_file" 2>/dev/null || true)"
      if [ -n "$_sid" ]; then
        _broot="{tmp_path}/mock-backups"
        mkdir -p "$_broot/pg" "$_broot/sets"
        _dump="$_broot/pg/dalton-pg-${{_sid}}.dump"
        printf 'PGDMP-%s' "$_sid" > "$_dump"
        _man="$_broot/sets/minio-manifest-${{_sid}}.json"
        printf '{{"version":2,"backup_set_id":"%s","objects":[]}}\\n' "$_sid" > "$_man"
        _dsha="$(shasum -a 256 "$_dump" | awk '{{print $1}}')"
        _dsz="$(wc -c < "$_dump" | tr -d '[:space:]')"
        _msha="$(shasum -a 256 "$_man" | awk '{{print $1}}')"
        printf '{{"version":1,"backup_set_id":"%s","dump_path":"%s","dump_size_bytes":%s,"dump_sha256":"%s","manifest_path":"%s","manifest_sha256":"%s","object_count":0,"reconcile_ok":true}}\\n' \\
          "$_sid" "$_dump" "$_dsz" "$_dsha" "$_man" "$_msha" > "$_broot/sets/backup-set-${{_sid}}.json"
        echo "{now_str} ok  16G ${{_dump}} set=${{_sid}}" >> "{backup_log}"
      else
        echo "{now_str} ok  16G /backups/fresh.dump" >> "{backup_log}"
      fi
      exit 0
    elif [[ "$*" == *"com.dalton.research-host"* ]]; then
      c=$(( $(cat "{host_ks_count}") + 1 ))
      echo "$c" > "{host_ks_count}"
      echo "launchctl:kickstart:research-host:#${{c}}" >> "{events_trace}"
      if [ "$c" -eq 1 ] && [ "{1 if host_kickstart_fail else 0}" = "1" ]; then
        exit 1
      fi
      if [ "$c" -eq 1 ] && [ "{1 if host_kickstart_no_pid_change else 0}" = "1" ]; then
        exit 0
      fi
      if [ "$c" -eq 1 ] && [ "{1 if host_pid_old_then_missing_after_ks else 0}" = "1" ]; then
        exit 0
      fi
      if [ "$c" -ge 2 ] && [ "{1 if revert_host_kickstart_fail else 0}" = "1" ]; then
        exit 1
      fi
      if [ "$c" -ge 2 ] && [ "{1 if revert_host_kickstart_no_pid_change else 0}" = "1" ]; then
        exit 0
      fi
      if [ "$c" -ge 2 ] && [ "{1 if revert_host_pid_missing else 0}" = "1" ]; then
        exit 0
      fi
      if [ "{corrupt_journal_on_host_ks_num}" -gt 0 ] && [ "$c" -eq "{corrupt_journal_on_host_ks_num}" ]; then
        rm -f "{journal_path}" 2>/dev/null || true
      fi
      cur_pid=$(cat "{host_pid_file}")
      echo $((cur_pid + 1)) > "{host_pid_file}"
      if [ "{1 if host_pid_missing_keep_draining else 0}" != "1" ]; then
        echo "0" > "{drain_state_file}"
      fi
      exit 0
    elif [[ "$*" == *"com.dalton.researchdata-bridge"* ]]; then
      c=$(( $(cat "{bridge_ks_count}") + 1 ))
      echo "$c" > "{bridge_ks_count}"
      echo "launchctl:kickstart:bridge:#${{c}}" >> "{events_trace}"
      exit 0
    fi
    ;;
  list)
    echo "123 0 com.dalton.researchdata-bridge"
    if [ "{1 if research_host_loaded else 0}" = "1" ]; then
      ks_c=$(cat "{host_ks_count}")
      if [ "$ks_c" -ge 2 ] && [ "{1 if revert_host_pid_missing else 0}" = "1" ]; then
        echo "- 0 com.dalton.research-host"
      elif [ "$ks_c" -ge 1 ] && [ "{1 if host_pid_old_then_missing_after_ks else 0}" = "1" ] && [ "$(cat "{host_pid_poll_count}")" -gt 1 ]; then
        echo "- 0 com.dalton.research-host"
      elif [ "$ks_c" -ge 1 ] && [ "{host_pid_missing_after_ks_polls}" -gt 0 ] && [ "$(cat "{host_pid_poll_count}")" -le "{host_pid_missing_after_ks_polls}" ]; then
        echo "- 0 com.dalton.research-host"
      else
        echo "$(cat "{host_pid_file}") 0 com.dalton.research-host"
      fi
    fi
    exit 0
    ;;
esac
echo "UNEXPECTED_LAUNCHCTL:$*" >&2
exit 99
"""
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
      if [ -f "{tmp_path}/bridge_ready.marker" ]; then
        echo "busy_check:post_bridge" >> "{events_trace}"
        cat "{post_bridge_busy_file}"
        exit 0
      fi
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
      cat <<JSON
{{"name":"dalton-langalpha","services":{{"backend":{{"image":"dalton-langalpha-backend:latest","environment":{{"INTERNAL_SERVICE_TOKEN":"{compose_config_secret}"}}}},"crawler":{{"image":"dalton-langalpha-backend","environment":{{"INTERNAL_SERVICE_TOKEN":"{compose_config_secret}"}}}},"edge":{{"volumes":["./web/releases:/srv-releases:ro"]}}}}}}
JSON
      exit 0
    elif [ "${{2:-}}" = "config" ] || [[ "$*" == *" config"* ]]; then
      echo "name: dalton-langalpha"
      echo "services:"
      echo "  backend:"
      echo "    image: dalton-langalpha-backend:latest"
      if [ -n "{compose_config_secret}" ]; then
        echo "    environment:"
        echo "      INTERNAL_SERVICE_TOKEN: {compose_config_secret}"
      fi
      echo "  crawler:"
      echo "    image: dalton-langalpha-backend"
      echo "  edge:"
      echo "    volumes:"
      echo "      - ./web/releases:/srv-releases:ro"
      exit 0
    elif [ "${{2:-}}" = "up" ] || [[ "$*" == *" up "* ]]; then
      echo "docker:compose_up:$*" >> "{events_trace}"
      exit 0
    fi
    ;;
esac
echo "UNEXPECTED_DOCKER:$*" >&2
exit 99
"""
    )

    rh_healthz_file = tmp_path / "rh_healthz.json"
    if research_host_healthz_json is not None:
        rh_healthz_file.write_text(research_host_healthz_json, encoding="utf-8")
    rh_healthz_after_ks_file = tmp_path / "rh_healthz_after_ks.json"
    if research_host_healthz_after_ks_json is not None:
        rh_healthz_after_ks_file.write_text(research_host_healthz_after_ks_json, encoding="utf-8")
    rh_healthz_revert_file = tmp_path / "rh_healthz_revert.json"
    if research_host_healthz_revert_json is not None:
        rh_healthz_revert_file.write_text(research_host_healthz_revert_json, encoding="utf-8")

    (fake_bin / "curl").write_text(
        f"""#!/bin/bash
set -euo pipefail
echo "$*" >> "{curl_argv_trace}"
has_write_code=0
if [[ "$*" == *"%{{http_code}}"* ]]; then
  has_write_code=1
fi
if [[ "$*" == *":8951/admin/drain"* ]]; then
  hdr="$(cat)"
  if [ "{1 if drain_return_401 else 0}" = "1" ] || [ "$hdr" != "Authorization: Bearer {expected_admin_token}" ]; then
    echo "curl:research_host_drain:401" >> "{events_trace}"
    if [ "$has_write_code" = "1" ]; then
      printf '{{"ok":false,"status":"unauthorized"}}\\n401\\n'
      exit 0
    fi
    exit 22
  fi
  if [[ "$*" == *"-X POST"* ]]; then
    if [[ "$*" == *'"drain":false'* ]]; then
      if [ "{1 if undrain_post_fail else 0}" = "1" ]; then
        echo "curl:research_host_undrain_post:timeout" >> "{events_trace}"
        exit 28
      fi
      echo "0" > "{drain_state_file}"
      echo "curl:research_host_undrain_post" >> "{events_trace}"
      if [ "$has_write_code" = "1" ]; then
        printf '{{"ok":true,"draining":false,"in_flight":2}}\\n200\\n'
      else
        echo '{{"ok":true,"draining":false,"in_flight":2}}'
      fi
      exit 0
    fi
    echo "1" > "{drain_state_file}"
    echo "curl:research_host_drain_post" >> "{events_trace}"
    if [ "{1 if drain_timeout else 0}" = "1" ] || [ "{drain_polls_before_zero}" -gt 0 ]; then
      body='{{"ok":true,"draining":true,"in_flight":2}}'
    else
      body='{{"ok":true,"draining":true,"in_flight":0}}'
    fi
    if [ "$has_write_code" = "1" ]; then
      printf '%s\\n200\\n' "$body"
    else
      printf '%s\\n' "$body"
    fi
    exit 0
  else
    p=$(( $(cat "{drain_poll_count}") + 1 ))
    echo "$p" > "{drain_poll_count}"
    echo "curl:research_host_drain_get:#${{p}}" >> "{events_trace}"
    if [ "{drain_get_fail_polls_after_ks}" -gt 0 ] && [ "$(cat "{host_ks_count}")" -ge 1 ]; then
      af_file="{tmp_path}/drain_get_after_ks.count"
      af=$(( $(cat "$af_file" 2>/dev/null || echo 0) + 1 ))
      echo "$af" > "$af_file"
      if [ "$af" -le "{drain_get_fail_polls_after_ks}" ]; then
        echo "curl:research_host_drain_get:timeout#${{af}}" >> "{events_trace}"
        exit 28
      fi
    fi
    if [ -n "{send_signal_on_drain_poll}" ] && [ "$p" -eq 1 ]; then
      echo "ready" > "{tmp_path}/drain_started.marker"
      /bin/sleep 0.4
    fi
    if [ "$(cat "{drain_state_file}")" = "0" ]; then
      body='{{"ok":true,"draining":false,"in_flight":0}}'
    elif [ "{1 if drain_timeout else 0}" = "1" ]; then
      body='{{"ok":true,"draining":true,"in_flight":2}}'
    elif [ "$p" -ge "{drain_polls_before_zero}" ]; then
      body='{{"ok":true,"draining":true,"in_flight":0}}'
    else
      body='{{"ok":true,"draining":true,"in_flight":1}}'
    fi
    if [ "$has_write_code" = "1" ]; then
      printf '%s\\n200\\n' "$body"
    else
      printf '%s\\n' "$body"
    fi
    exit 0
  fi
fi
if [[ "$*" == *":8951/admin/health"* ]]; then
  hdr="$(cat)"
  if [ "$hdr" != "Authorization: Bearer {expected_admin_token}" ]; then
    echo "curl:research_host_admin_health:401" >> "{events_trace}"
    exit 22
  fi
  hc=$(cat "{host_ks_count}")
  if [ "$hc" -eq 0 ] && [ "$(cat "{drain_state_file}")" = "0" ] && ! grep -q "curl:research_host_undrain_post" "{events_trace}" 2>/dev/null; then
    echo "curl:research_host_pre_healthz" >> "{events_trace}"
  else
    echo "curl:research_host_healthz" >> "{events_trace}"
  fi
  if [ "$hc" -ge 2 ] && [ -f "{rh_healthz_revert_file}" ]; then
    cat "{rh_healthz_revert_file}"
    exit 0
  fi
  if [ "$hc" -eq 1 ] && [ -f "{rh_healthz_after_ks_file}" ]; then
    cat "{rh_healthz_after_ks_file}"
    exit 0
  fi
  if [ -f "{rh_healthz_file}" ]; then
    cat "{rh_healthz_file}"
    exit 0
  fi
  if [ "$(cat "{drain_state_file}")" = "1" ]; then
    echo '{{"ok":false,"draining":true,"in_flight":2}}'
  else
    echo '{{"ok":true,"draining":false,"in_flight":0}}'
  fi
  exit 0
fi
if [[ "$*" == *":8951/healthz"* ]]; then
  if [ "$(cat "{drain_state_file}")" = "1" ]; then
    echo '{{"ok":false,"draining":true,"in_flight":2}}'
  else
    echo '{{"ok":true,"draining":false,"in_flight":0}}'
  fi
  exit 0
fi
if [[ "$*" == *":8960/admin/drain"* ]]; then
  hdr="$(cat)"
  if [ "$hdr" != "Authorization: Bearer {_TEST_BRIDGE_ADMIN_TOKEN}" ]; then
    echo "curl:bridge_drain:401" >> "{events_trace}"
    if [ "$has_write_code" = "1" ]; then
      printf '{{"ok":false,"error":"Unauthorized"}}\\n401\\n'
      exit 0
    fi
    exit 22
  fi
  if [[ "$*" == *'"drain":false'* ]]; then
    echo "curl:bridge_undrain_post" >> "{events_trace}"
    body='{{"ok":true,"draining":false,"inflight":0,"queued":0,"ingest_inflight":0}}'
  else
    echo "curl:bridge_drain_post" >> "{events_trace}"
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
  bc=$(cat "{bridge_ks_count}")
  bh=$(cat "{bridge_hz_count}")
  bh=$((bh + 1))
  echo "$bh" > "{bridge_hz_count}"
  echo "curl:bridge_healthz:#${{bc}}:try${{bh}}" >> "{events_trace}"
  if [ "$bc" -eq 1 ] && [ "$bh" -le "{bridge_health_fail_polls}" ]; then
    exit 28
  fi
  if [ "$bc" -eq 1 ] && [ "{1 if bridge_healthz_uninitialized else 0}" = "1" ]; then
    echo '{{"ok":true,"status":"ok","draining":false,"server_version":"unknown"}}'
    exit 0
  fi
  if [ "$bc" -ge 2 ] && [ "{1 if revert_bridge_health_fail else 0}" = "1" ]; then
    echo '{{"ok":false,"draining":false,"server_version":"unknown"}}'
    exit 0
  fi
  if [ "$bc" -eq 1 ]; then
    echo "ready" > "{tmp_path}/bridge_ready.marker"
  fi
  echo '{{"ok":true,"status":"ok","draining":false,"server_version":"1.0.0"}}'
  exit 0
fi
if [[ "$*" == *":8000/health"* ]]; then
  bhc=$(( $(cat "{backend_health_count}") + 1 ))
  echo "$bhc" > "{backend_health_count}"
  echo "curl:backend_health:#${{bhc}}" >> "{events_trace}"
  if [ "{1 if backend_health_fail else 0}" = "1" ] && [ "$bhc" -le 81 ]; then
    echo "503"
    exit 22
  fi
  echo "200"
  exit 0
fi
echo "UNEXPECTED_CURL:$*" >&2
exit 99
"""
    )

    (fake_bin / "uv").write_text(
        f"""#!/bin/bash
set -euo pipefail
echo "uv:$*" >> "{uv_trace}"
echo "uv:$*" >> "{events_trace}"
head_sha="$(git -C "{repo}" rev-parse HEAD)"
if [ "{1 if uv_sync_fail else 0}" = "1" ] && [ "$head_sha" = "{v2}" ]; then
  echo "error: Failed to sync .venv on v2" >&2
  exit 1
fi
if [ "{1 if revert_uv_sync_fail else 0}" = "1" ] && [ "$head_sha" = "{v1}" ]; then
  echo "error: Failed to sync .venv on v1 revert" >&2
  exit 1
fi
exit 0
"""
    )
    (fake_bin / "pnpm").write_text("#!/bin/bash\nexit 0\n")
    drain_started_marker = tmp_path / "drain_started.marker"
    if send_signal_on_drain_poll:
        (fake_bin / "sleep").write_text("#!/bin/bash\nexec /bin/sleep 0.2\n")
    else:
        (fake_bin / "sleep").write_text("#!/bin/bash\nexit 0\n")
    for name in ("date", "git", "launchctl", "docker", "curl", "uv", "pnpm", "sleep"):
        (fake_bin / name).chmod(0o755)
    (fake_bin / "python3").symlink_to(sys.executable)

    return {
        "repo": repo,
        "v1": v1,
        "v2": v2,
        "fake_bin": fake_bin,
        "backup_log": backup_log,
        "basebackup_log": basebackup_log,
        "incr_script": incr_script,
        "lock_file": tmp_path / "locks/deploy_main.lock",
        "events_trace": events_trace,
        "uv_trace": uv_trace,
        "curl_argv_trace": curl_argv_trace,
        "self_test_trace": self_test_trace,
        "launch_agents_dir": launch_agents_dir,
        "host_env_file": host_env_file,
        "drain_state_file": drain_state_file,
        "drain_started_marker": drain_started_marker,
    }


def _run_deploy(
    ctx: dict[str, Path | str],
    tmp_path: Path,
    *,
    args: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
    use_default_bridge_timeouts: bool = False,
) -> subprocess.CompletedProcess[str]:
    repo = Path(ctx["repo"])
    env = {
        "PATH": f"{ctx['fake_bin']}:/bin:/usr/bin",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "DALTON_REPO_ROOT": str(repo),
        "DALTON_PG_BACKUP_LOG": str(ctx["backup_log"]),
        "DALTON_PG_BASEBACKUP_LOG": str(ctx["basebackup_log"]),
        "DALTON_PG_BASEBACKUP_DETAIL_LOG": str(tmp_path / "pg-basebackup-detail.log"),
        "DALTON_PG_INCREMENTAL_BACKUP_SCRIPT": str(ctx["incr_script"]),
        "DALTON_DEPLOY_LOCK_FILE": str(ctx["lock_file"]),
        "DALTON_LAUNCH_AGENTS_DIR": str(ctx["launch_agents_dir"]),
        "DALTON_RESEARCH_HOST_ENV_FILE": str(ctx["host_env_file"]),
        "DALTON_ALEMBIC_QUERY_RETRY_DELAY_S": "0",
        "DALTON_BRIDGE_POLL_INTERVAL": "0",
        "DALTON_RESEARCH_HOST_POLL_INTERVAL": "0",
        "DALTON_RESEARCH_HOST_DRAIN_TIMEOUT": "30",
        "DALTON_RESEARCH_HOST_WAIT_TIMEOUT": "30",
        # The fake backend stays unhealthy for its first 81 polls; pin the former 80-poll wait so
        # those scenarios still exhaust it (the production default is longer).
        "DALTON_BACKEND_HEALTH_WAIT_TRIES": "80",
    }
    if not use_default_bridge_timeouts:
        env["DALTON_BRIDGE_WAIT_TIMEOUT"] = "30"
    if extra_env:
        env.update(extra_env)
    cmd = ["bash", str(repo / "scripts/dalton/ops/prod/deploy_main.sh"), "--local-build", *(args or [])]
    return subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)


def _assert_no_test_tokens(res: subprocess.CompletedProcess[str], extra_secrets: tuple[str, ...] = ()) -> None:
    combined = res.stdout + "\n" + res.stderr
    for secret in (
        _TEST_ADMIN_TOKEN,
        _TEST_HOST_TOKEN,
        _TEST_BRIDGE_TOKEN,
        _TEST_BRIDGE_ADMIN_TOKEN,
        _TEST_REPO_SERVICE_TOKEN,
        *extra_secrets,
    ):
        assert secret not in combined, f"Secret token leaked in output: {secret}"


def test_bridge_self_test_failure_skips_backend_restart_and_reverts(tmp_path: Path) -> None:
    """Even without --bridge, a failing researchdata-bridge self-test aborts before backend restart,
    reverts code, prints at most the last 20 lines, and redacts all secret tokens."""
    ctx = _setup_bridge_deploy_env(
        tmp_path,
        bridge_self_test_fail=True,
        bridge_self_test_lines=30,
    )
    res = _run_deploy(ctx, tmp_path, args=[])
    assert res.returncode != 0
    _assert_no_test_tokens(res)
    assert "[REDACTED]" in res.stderr
    assert "ImportError: No module named broken_dep" in res.stderr
    assert "bridge-diag-line-1 " not in res.stderr
    assert "bridge-diag-line-30 " in res.stderr
    assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v1"]
    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert "self_test:bridge" in events
    assert not any(e.startswith("docker:restart") or e.startswith("docker:compose_up") for e in events)
    assert not any(e.startswith("launchctl:kickstart") for e in events)


def test_research_host_self_test_failure_reverts_and_redacts_tokens(tmp_path: Path) -> None:
    """With --bridge, a failing research-host self-test aborts before restarting any service,
    reverts code to PRE_FF, and redacts all test tokens from stderr/stdout."""
    ctx = _setup_bridge_deploy_env(
        tmp_path,
        research_host_loaded=True,
        research_host_self_test_fail=True,
    )
    res = _run_deploy(ctx, tmp_path, args=["--bridge"])
    assert res.returncode != 0
    _assert_no_test_tokens(res)
    assert "[REDACTED]" in res.stderr
    assert "ImportError: broken research_host dependency" in res.stderr
    assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v1"]
    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert "self_test:bridge" in events
    assert "self_test:research_host" in events
    assert not any(e.startswith("docker:restart") or e.startswith("docker:compose_up") for e in events)
    assert not any(e.startswith("launchctl:kickstart") for e in events)


def test_self_test_failure_redacts_bare_tokens_from_actual_env_files(tmp_path: Path) -> None:
    """Self-test failure output containing ONLY bare token values (no KEY= or Bearer prefix)
    is redacted using parsed credentials from actual plist --env-file, --repo-env-file,
    DALTON_BRIDGE_ENV_FILE, and DALTON_REPO_ENV_FILE (including quotes, trailing comments,
    and ${VAR} interpolation)."""
    bare_admin = "bareAdminTok_77aa88bb99cc"
    bare_host = "interpPrefix_bareHostTok_1122"
    bare_bridge = "bareBridgeTok_33dd44ee55ff"
    bare_repo_svc = "bareRepoSvcTok_6677889900"

    custom_dir = tmp_path / "custom_cfg"
    custom_dir.mkdir()
    custom_repo_env = custom_dir / "custom-repo.env"
    custom_repo_env.write_text(
        f'DALTON_HOST_PLATFORM=macos\n'
        f'TOKEN_PREFIX=interpPrefix\n'
        f'INTERNAL_SERVICE_TOKEN="{bare_repo_svc}" # inline repo comment\n',
        encoding="utf-8",
    )
    custom_host_env = custom_dir / "custom-host.env"
    custom_host_env.write_text(
        f'DALTON_RESEARCH_ADMIN_TOKEN="{bare_admin}" # inline admin comment\n'
        f'DALTON_RESEARCH_HOST_TOKEN="${{TOKEN_PREFIX}}_bareHostTok_1122" # interpolated\n',
        encoding="utf-8",
    )
    custom_bridge_env = custom_dir / "custom-bridge.env"
    custom_bridge_env.write_text(
        f"DALTON_BRIDGE_TOKEN='{bare_bridge}' # single-quoted bridge comment\n",
        encoding="utf-8",
    )

    # Case 1: research-host self-test fails emitting ONLY bare tokens (admin, host, repo service)
    c1 = tmp_path / "host_bare"
    c1.mkdir()
    ctx1 = _setup_bridge_deploy_env(
        c1,
        research_host_loaded=True,
        research_host_self_test_fail=True,
        bare_token_only_self_test_fail=True,
        bare_tokens_to_emit=[bare_admin, bare_host, bare_repo_svc],
        alt_plist_host_env_file=custom_host_env,
        alt_plist_repo_env_file=custom_repo_env,
        alt_plist_bridge_env_file=custom_bridge_env,
    )
    res1 = _run_deploy(ctx1, c1, args=["--bridge"])
    assert res1.returncode != 0
    _assert_no_test_tokens(res1, (bare_admin, bare_host, bare_bridge, bare_repo_svc))
    assert "fatal-host-crash [REDACTED]" in res1.stderr

    # Case 2: bridge self-test fails emitting ONLY bare tokens (bridge + repo service)
    c2 = tmp_path / "bridge_bare"
    c2.mkdir()
    ctx2 = _setup_bridge_deploy_env(
        c2,
        bridge_self_test_fail=True,
        bare_token_only_self_test_fail=True,
        bare_tokens_to_emit=[bare_bridge, bare_repo_svc],
        alt_plist_host_env_file=custom_host_env,
        alt_plist_repo_env_file=custom_repo_env,
        alt_plist_bridge_env_file=custom_bridge_env,
    )
    res2 = _run_deploy(ctx2, c2, args=[])
    assert res2.returncode != 0
    _assert_no_test_tokens(res2, (bare_admin, bare_host, bare_bridge, bare_repo_svc))
    assert "fatal-bridge-crash [REDACTED]" in res2.stderr


def test_venv_sync_failure_reverts_without_restarting_backend(tmp_path: Path) -> None:
    """Host .venv sync failure stops and reverts both with --bridge and on regular deploy when
    self-test uses repo .venv, keeping uv sync arguments unchanged."""
    for idx, args in enumerate(([], ["--bridge"])):
        case_dir = tmp_path / f"case_{idx}"
        case_dir.mkdir()
        ctx = _setup_bridge_deploy_env(case_dir, uv_sync_fail=True)
        res = _run_deploy(ctx, case_dir, args=args)
        assert res.returncode != 0
        _assert_no_test_tokens(res)
        assert "host venv sync failed" in res.stderr
        assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v1"]
        uv_lines = Path(ctx["uv_trace"]).read_text().splitlines()
        assert uv_lines[0] == "uv:sync --frozen -q"
        events = Path(ctx["events_trace"]).read_text().splitlines()
        assert not any(e.startswith("docker:restart") or e.startswith("docker:compose_up") for e in events)


def test_bridge_flag_restarts_research_host_then_bridge_before_backend_health(tmp_path: Path) -> None:
    """With --bridge and loaded research-host:
    1) self-tests run with -B (dont_write_bytecode=True) using plist interpreter, PYTHONPATH, WorkingDirectory
    2) research-host drains via :8951/admin/drain (token via stdin, never on argv) -> kickstart -> :8951/healthz
    3) researchdata-bridge kickstarts -> :8960/healthz
    4) backend restarts and checks :8000/health last."""
    ctx = _setup_bridge_deploy_env(
        tmp_path,
        research_host_loaded=True,
        with_plists=True,
        drain_polls_before_zero=1,
    )
    res = _run_deploy(ctx, tmp_path, args=["--bridge"])
    assert res.returncode == 0, res.stdout + res.stderr
    _assert_no_test_tokens(res)
    curl_argv = Path(ctx["curl_argv_trace"]).read_text()
    assert _TEST_ADMIN_TOKEN not in curl_argv
    assert _TEST_HOST_TOKEN not in curl_argv
    assert _TEST_BRIDGE_TOKEN not in curl_argv

    # Verify plist interpreter, -B (dont_write_bytecode=True), PYTHONPATH, and WorkingDirectory
    st_lines = Path(ctx["self_test_trace"]).read_text().splitlines()
    repo = Path(ctx["repo"])
    bridge_st = [line for line in st_lines if line.startswith("bridge:")][0]
    host_st = [line for line in st_lines if line.startswith("research_host:")][0]
    assert "--self-test" in bridge_st
    assert "dont_write=True" in bridge_st
    assert f"pp={repo}/src:{repo}" in bridge_st
    assert str((repo / "scripts/dalton/research_runtime").resolve()) in bridge_st
    assert "--self-test" in host_st
    assert "dont_write=True" in host_st
    assert f"pp={repo}/src:{repo}" in host_st
    assert str(repo.resolve()) in host_st

    # Verify strict order
    events = Path(ctx["events_trace"]).read_text().splitlines()
    idx_bridge_st = events.index("self_test:bridge")
    idx_host_st = events.index("self_test:research_host")
    idx_drain_post = events.index("curl:research_host_drain_post")
    idx_drain_get = events.index("curl:research_host_drain_get:#1")
    idx_host_ks = events.index("launchctl:kickstart:research-host:#1")
    idx_host_hz = events.index("curl:research_host_healthz")
    idx_bridge_ks = events.index("launchctl:kickstart:bridge:#1")
    idx_bridge_hz = events.index("curl:bridge_healthz:#1:try1")
    idx_backend_restart = next(i for i, e in enumerate(events) if e.startswith("docker:restart"))
    idx_backend_health = next(i for i, e in enumerate(events) if e.startswith("curl:backend_health"))

    assert (
        idx_bridge_st
        < idx_host_st
        < idx_drain_post
        < idx_drain_get
        < idx_host_ks
        < idx_host_hz
        < idx_bridge_ks
        < idx_bridge_hz
        < idx_backend_restart
        < idx_backend_health
    ), f"Unexpected order: {events}"


def test_research_host_drain_timeout_undrains_without_kickstart(tmp_path: Path) -> None:
    """When :8951/admin/drain never reaches in_flight == 0 before timeout, deploy sends
    drain:false to the still-running old process and verifies /healthz recovers,
    NEVER calls launchctl kickstart -k (preserving in-flight requests), records
    research_host in the pending-restart state file, and continues deploying without
    reverting the backend."""
    ctx = _setup_bridge_deploy_env(
        tmp_path,
        research_host_loaded=True,
        drain_timeout=True,
    )
    res = _run_deploy(ctx, tmp_path, args=["--bridge"])
    assert res.returncode == 0, res.stdout + res.stderr
    _assert_no_test_tokens(res)
    assert "research-host drain timed out" in res.stderr
    assert "research-host undrained and accepting requests" in res.stdout
    assert "research_host_skipped=1" in res.stdout
    assert "pending_host_restarts=research_host" in res.stdout
    assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v2"]
    assert Path(ctx["drain_state_file"]).read_text().strip() == "0"
    pending_file = Path(ctx["lock_file"]).parent / "deploy_pending_host_restarts.state"
    assert pending_file.is_file()
    assert "research_host" in pending_file.read_text(encoding="utf-8").splitlines()

    events = Path(ctx["events_trace"]).read_text().splitlines()
    idx_drain_post = events.index("curl:research_host_drain_post")
    idx_undrain_post = events.index("curl:research_host_undrain_post")
    idx_host_hz = events.index("curl:research_host_healthz")
    assert idx_drain_post < idx_undrain_post < idx_host_hz
    assert not any("kickstart:research-host" in e for e in events)
    assert "git:reset" not in events
    assert any("kickstart:bridge" in e for e in events)
    assert any(e.startswith("docker:restart") for e in events)


def test_research_host_drain_timeout_migrating_deploy_still_undrains(tmp_path: Path) -> None:
    """On a migrating deploy, a pre-restart drain timeout still restores drain=false and
    verifies /healthz on the running old research-host, records pending restart without
    reverting, and lets the migration deploy complete."""
    ctx = _setup_bridge_deploy_env(
        tmp_path,
        research_host_loaded=True,
        drain_timeout=True,
        with_migration_change=True,
    )
    res = _run_deploy(ctx, tmp_path, args=["--bridge"])
    assert res.returncode == 0, res.stdout + res.stderr
    _assert_no_test_tokens(res)
    assert "research-host undrained and accepting requests" in res.stdout
    assert "pending_host_restarts=research_host" in res.stdout
    assert Path(ctx["drain_state_file"]).read_text().strip() == "0"

    events = Path(ctx["events_trace"]).read_text().splitlines()
    idx_drain_post = events.index("curl:research_host_drain_post")
    idx_undrain_post = events.index("curl:research_host_undrain_post")
    idx_host_hz = events.index("curl:research_host_healthz")
    assert idx_drain_post < idx_undrain_post < idx_host_hz
    assert not any("kickstart:research-host" in e for e in events)


def test_research_host_signal_during_drain_undrains_without_kickstart(tmp_path: Path) -> None:
    """When SIGTERM arrives after drain began and before kickstart, the signal handler sends
    drain=false and verifies /healthz recovery without calling launchctl kickstart -k."""
    ctx = _setup_bridge_deploy_env(
        tmp_path,
        research_host_loaded=True,
        drain_polls_before_zero=50,
        send_signal_on_drain_poll="TERM",
        bridge_clock_step_s=1,
    )
    repo = Path(ctx["repo"])
    env = {
        "PATH": f"{ctx['fake_bin']}:/bin:/usr/bin",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "DALTON_REPO_ROOT": str(repo),
        "DALTON_PG_BACKUP_LOG": str(ctx["backup_log"]),
        "DALTON_PG_BASEBACKUP_LOG": str(ctx["basebackup_log"]),
        "DALTON_PG_BASEBACKUP_DETAIL_LOG": str(tmp_path / "pg-basebackup-detail.log"),
        "DALTON_PG_INCREMENTAL_BACKUP_SCRIPT": str(ctx["incr_script"]),
        "DALTON_DEPLOY_LOCK_FILE": str(ctx["lock_file"]),
        "DALTON_LAUNCH_AGENTS_DIR": str(ctx["launch_agents_dir"]),
        "DALTON_RESEARCH_HOST_ENV_FILE": str(ctx["host_env_file"]),
        "DALTON_ALEMBIC_QUERY_RETRY_DELAY_S": "0",
        "DALTON_BRIDGE_POLL_INTERVAL": "0",
        "DALTON_RESEARCH_HOST_POLL_INTERVAL": "1",
        "DALTON_RESEARCH_HOST_DRAIN_TIMEOUT": "300",
        "DALTON_RESEARCH_HOST_WAIT_TIMEOUT": "30",
        "DALTON_BRIDGE_WAIT_TIMEOUT": "30",
    }
    proc = subprocess.Popen(
        ["bash", str(repo / "scripts/dalton/ops/prod/deploy_main.sh"), "--local-build", "--bridge"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    marker = Path(ctx["drain_started_marker"])
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        if marker.exists():
            proc.send_signal(signal.SIGTERM)
            break
        if proc.poll() is not None:
            break
        time.sleep(0.05)
    stdout, stderr = proc.communicate(timeout=30)
    assert marker.exists(), f"Drain marker never created: rc={proc.returncode}\n{stdout}\n{stderr}"
    assert proc.returncode == 143, f"Expected 143, got {proc.returncode}: {stdout}\n{stderr}"
    for secret in (_TEST_ADMIN_TOKEN, _TEST_HOST_TOKEN, _TEST_BRIDGE_TOKEN):
        assert secret not in (stdout + "\n" + stderr)
    assert Path(ctx["drain_state_file"]).read_text().strip() == "0"

    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert "curl:research_host_drain_post" in events
    idx_undrain = events.index("curl:research_host_undrain_post")
    idx_hz = events.index("curl:research_host_healthz")
    assert idx_undrain < idx_hz
    assert not any("kickstart:research-host" in e for e in events)


def test_admin_token_dotenv_comments_alt_plist_path_and_401(tmp_path: Path) -> None:
    """1) Admin token is parsed with dotenv rules (quotes + inline comments) from plist --env-file
    (taking precedence over default ~/.config/dalton/research-host.env) and passed via stdin only.
    2) HTTP 401 on /admin/drain aborts cleanly before kickstart without leaking tokens."""
    real_alt_token = "alt-quoted-admin-tok-8899aabb"

    # Case 1: alt plist --env-file with quotes + trailing comment succeeds (default file has wrong decoy)
    c1 = tmp_path / "alt_comment_ok"
    c1.mkdir()
    alt_env = c1 / "override/research-host-prod.env"
    alt_env.parent.mkdir(parents=True)
    alt_env.write_text(
        f'DALTON_RESEARCH_ADMIN_TOKEN="{real_alt_token}" # production admin token comment\n'
        f'DALTON_RESEARCH_HOST_TOKEN="{_TEST_HOST_TOKEN}" # host token comment\n',
        encoding="utf-8",
    )
    ctx1 = _setup_bridge_deploy_env(
        c1,
        research_host_loaded=True,
        with_plists=True,
        expected_admin_token=real_alt_token,
        host_env_content='DALTON_RESEARCH_ADMIN_TOKEN="wrong-default-decoy-token"\n',
        alt_plist_host_env_file=alt_env,
        drain_polls_before_zero=0,
    )
    res1 = _run_deploy(ctx1, c1, args=["--bridge"])
    assert res1.returncode == 0, res1.stdout + res1.stderr
    _assert_no_test_tokens(res1, (real_alt_token,))
    curl_argv1 = Path(ctx1["curl_argv_trace"]).read_text()
    assert real_alt_token not in curl_argv1
    events1 = Path(ctx1["events_trace"]).read_text().splitlines()
    assert "curl:research_host_drain_post" in events1
    assert "launchctl:kickstart:research-host:#1" in events1

    # Case 2: HTTP 401 on /admin/drain skips kickstart, records pending restart, does not revert, and never leaks tokens
    c2 = tmp_path / "drain_401"
    c2.mkdir()
    ctx2 = _setup_bridge_deploy_env(
        c2,
        research_host_loaded=True,
        with_plists=True,
        drain_return_401=True,
    )
    res2 = _run_deploy(ctx2, c2, args=["--bridge"])
    assert res2.returncode == 0, res2.stdout + res2.stderr
    _assert_no_test_tokens(res2)
    assert "401" in res2.stderr
    assert "research_host_skipped=1" in res2.stdout
    assert "pending_host_restarts=research_host" in res2.stdout
    assert subprocess.check_output(["git", "-C", str(ctx2["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx2["v2"]
    events2 = Path(ctx2["events_trace"]).read_text().splitlines()
    assert "curl:research_host_drain:401" in events2
    assert not any("kickstart:research-host" in e for e in events2)
    assert "git:reset" not in events2
    assert any("kickstart:bridge" in e for e in events2)
    assert any(e.startswith("docker:restart") for e in events2)


def test_research_host_health_requires_guidepoint_lock_when_target_owner_is_research_host(tmp_path: Path) -> None:
    """When target_owner == research_host_8951:
    1) /healthz returning ok:true but owner_lock_held:false (standby:true) is rejected and reverts.
    2) /healthz returning ok:true with owner_lock_held:true and standby:false succeeds."""
    # Case 1: ok:true but NOT holding lock (standby fallback) -> rejected
    c1 = tmp_path / "standby_rejected"
    c1.mkdir()
    ctx1 = _setup_bridge_deploy_env(
        c1,
        research_host_loaded=True,
        handoff_target_owner="research_host_8951",
        research_host_healthz_json=json.dumps(
            {
                "ok": True,
                "draining": False,
                "in_flight": 0,
                "probes": {
                    "guidepoint": {
                        "owner_lock_held": False,
                        "standby": True,
                        "target_owner": "legacy_proxy_8943",
                    }
                },
            }
        ),
    )
    res1 = _run_deploy(ctx1, c1, args=["--bridge"])
    assert res1.returncode != 0
    assert "research-host health" in (res1.stdout + res1.stderr)
    assert subprocess.check_output(["git", "-C", str(ctx1["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx1["v1"]
    events1 = Path(ctx1["events_trace"]).read_text().splitlines()
    assert not any("kickstart:bridge" in e for e in events1)
    assert not any(e.startswith("docker:restart") for e in events1)

    # Case 2: ok:true AND owner_lock_held:true AND standby:false -> accepted
    c2 = tmp_path / "lock_held_ok"
    c2.mkdir()
    ctx2 = _setup_bridge_deploy_env(
        c2,
        research_host_loaded=True,
        handoff_target_owner="research_host_8951",
        research_host_healthz_json=json.dumps(
            {
                "ok": True,
                "draining": False,
                "in_flight": 0,
                "probes": {
                    "guidepoint": {
                        "owner_lock_held": True,
                        "standby": False,
                        "target_owner": "research_host_8951",
                    }
                },
            }
        ),
    )
    res2 = _run_deploy(ctx2, c2, args=["--bridge"])
    assert res2.returncode == 0, res2.stdout + res2.stderr
    assert "research-host health ok" in res2.stdout


def test_bridge_health_slow_cold_start_succeeds_within_budget(tmp_path: Path) -> None:
    """Bridge health wait allows slow cold starts (>=20s/request, >=90s total budget):
    even when the first 2 polls take ~80s total (exceeding the old 30s budget), a healthy
    response on attempt 3 succeeds without triggering revert."""
    ctx = _setup_bridge_deploy_env(
        tmp_path,
        research_host_loaded=False,
        bridge_health_fail_polls=2,
        bridge_clock_step_s=20,
    )
    res = _run_deploy(ctx, tmp_path, args=["--bridge"], use_default_bridge_timeouts=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "bridge health ok" in res.stdout

    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert "curl:bridge_healthz:#1:try1" in events
    assert "curl:bridge_healthz:#1:try2" in events
    assert "curl:bridge_healthz:#1:try3" in events

    # Verify curl --max-time for bridge /healthz is at least 20s (default 35s)
    bridge_curl_lines = [
        line for line in Path(ctx["curl_argv_trace"]).read_text().splitlines() if ":8960/healthz" in line
    ]
    assert len(bridge_curl_lines) >= 3
    first_tokens = bridge_curl_lines[0].split()
    max_time_val = int(first_tokens[first_tokens.index("--max-time") + 1])
    assert max_time_val >= 20, f"Expected bridge --max-time >= 20, got {max_time_val}"


def test_revert_skips_research_services_restart_when_old_venv_sync_fails(tmp_path: Path) -> None:
    """When revert fails to re-sync old .venv, deploy skips restarting repo-.venv research-host
    and bridge, records skipped restarts in failed_steps, and prints clear manual recovery steps
    (restore .venv first, then restart in order and verify health)."""
    ctx = _setup_bridge_deploy_env(
        tmp_path,
        research_host_loaded=True,
        backend_health_fail=True,
        revert_uv_sync_fail=True,
    )
    res = _run_deploy(ctx, tmp_path, args=["--bridge"])
    assert res.returncode != 0
    _assert_no_test_tokens(res)
    assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v1"]

    events = Path(ctx["events_trace"]).read_text().splitlines()
    idx_reset = events.index("git:reset")
    post_reset = events[idx_reset:]
    assert not any("kickstart:research-host" in e for e in post_reset), f"Unexpected host kickstart: {post_reset}"
    assert not any("kickstart:bridge" in e for e in post_reset), f"Unexpected bridge kickstart: {post_reset}"

    assert "POST-REVERT REPORT: FAILED" in res.stdout
    assert "uv_sync" in res.stdout
    assert "research_host_revert_skipped_uv_sync" in res.stdout
    assert "bridge_revert_skipped_uv_sync" in res.stdout
    assert "已跳过的重启" in res.stdout
    assert "uv sync --frozen" in res.stdout
    assert "com.dalton.research-host" in res.stdout
    assert "com.dalton.researchdata-bridge" in res.stdout


def test_bridge_flag_skips_research_host_when_not_loaded(tmp_path: Path) -> None:
    """When com.dalton.research-host is not loaded in launchd, --bridge prints a clear explanation,
    skips research-host self-test/drain/restart, and still updates researchdata-bridge."""
    ctx = _setup_bridge_deploy_env(
        tmp_path,
        research_host_loaded=False,
        with_plists=False,
    )
    res = _run_deploy(ctx, tmp_path, args=["--bridge"])
    assert res.returncode == 0, res.stdout + res.stderr
    _assert_no_test_tokens(res)
    assert "com.dalton.research-host" in res.stdout
    assert "skipping" in res.stdout.lower()

    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert "self_test:bridge" in events
    assert "self_test:research_host" not in events
    assert not any("research_host" in e for e in events)
    assert not any("kickstart:research-host" in e for e in events)
    idx_bridge_ks = events.index("launchctl:kickstart:bridge:#1")
    idx_bridge_hz = events.index("curl:bridge_healthz:#1:try1")
    idx_backend_health = next(i for i, e in enumerate(events) if e.startswith("curl:backend_health"))
    assert idx_bridge_ks < idx_bridge_hz < idx_backend_health


def test_revert_path_restarts_research_host_then_bridge_and_records_failures(tmp_path: Path) -> None:
    """1) On auto-revert after backend health failure, revert restarts research-host (with healthz)
    then bridge (with healthz) before backend revert & health check.
    2) When revert kickstart/health fails, failures appear in failed_steps and manual instructions
    include research_host_touched in 部署记录."""
    # Case 1: clean revert ordering
    c1 = tmp_path / "clean_revert"
    c1.mkdir()
    ctx1 = _setup_bridge_deploy_env(
        c1,
        research_host_loaded=True,
        backend_health_fail=True,
    )
    res1 = _run_deploy(ctx1, c1, args=["--bridge"])
    assert res1.returncode != 0
    _assert_no_test_tokens(res1)
    assert "POST-REVERT CHECK: research-host health OK" in res1.stdout
    assert "POST-REVERT CHECK: bridge health OK" in res1.stdout
    assert "POST-REVERT HEALTH REPORT: all revert steps and post-revert checks passed" in res1.stdout
    assert subprocess.check_output(["git", "-C", str(ctx1["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx1["v1"]

    events1 = Path(ctx1["events_trace"]).read_text().splitlines()
    idx_reset = events1.index("git:reset")
    post_reset = events1[idx_reset:]
    idx_rev_uv = next(i for i, e in enumerate(post_reset) if e.startswith("uv:sync"))
    idx_rev_host_ks = post_reset.index("launchctl:kickstart:research-host:#2")
    idx_rev_host_hz = post_reset.index("curl:research_host_healthz")
    idx_rev_bridge_ks = post_reset.index("launchctl:kickstart:bridge:#2")
    idx_rev_bridge_hz = post_reset.index("curl:bridge_healthz:#2:try2")
    idx_rev_backend = next(i for i, e in enumerate(post_reset) if e.startswith("docker:restart"))
    assert (
        idx_rev_uv
        < idx_rev_host_ks
        < idx_rev_host_hz
        < idx_rev_bridge_ks
        < idx_rev_bridge_hz
        < idx_rev_backend
    ), f"Unexpected post-reset order: {post_reset}"

    # Case 2: revert failures recorded in failed_steps + manual instructions + research_host_touched
    c2 = tmp_path / "failed_revert"
    c2.mkdir()
    ctx2 = _setup_bridge_deploy_env(
        c2,
        research_host_loaded=True,
        backend_health_fail=True,
        revert_host_kickstart_fail=True,
        revert_bridge_health_fail=True,
    )
    res2 = _run_deploy(ctx2, c2, args=["--bridge"])
    assert res2.returncode != 0
    _assert_no_test_tokens(res2)
    assert "POST-REVERT REPORT: FAILED" in res2.stdout
    assert "research_host_revert" in res2.stdout
    assert "bridge_health" in res2.stdout
    assert "部署记录:" in res2.stdout
    assert "research_host_touched=1" in res2.stdout
    assert "人工处理说明" in res2.stdout

    # Case 3: migrating deploy abort prints research_host_touched in 部署记录
    c3 = tmp_path / "migrating_abort"
    c3.mkdir()
    ctx3 = _setup_bridge_deploy_env(
        c3,
        research_host_loaded=True,
        backend_health_fail=True,
        with_migration_change=True,
    )
    res3 = _run_deploy(ctx3, c3, args=["--bridge"])
    assert res3.returncode != 0
    _assert_no_test_tokens(res3)
    assert "AUTO-REVERT ABORTED" in res3.stdout
    assert "research_host_touched=1" in res3.stdout


def test_research_host_and_bridge_self_test_cli_offline_no_writes_and_no_pycache(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify:
    1) Real research_host --self-test loads production host_connectors without network,
       Guidepoint lock acquisition, starting servers, or writing data (using create_autospec).
    2) Running deploy_main.sh's self-test functions with sanitized production plist templates
       under bash -euo pipefail passes -B and writes ZERO __pycache__ / .pyc files into a
       temporary checkout."""
    import src.dalton.research_host.__main__ as rh_main

    runtime_dir = _REPO_ROOT / "scripts/dalton/research_runtime"
    host_env = tmp_path / "research-host.env"
    host_env.write_text(
        f"DALTON_RESEARCH_HOST_TOKEN={_TEST_HOST_TOKEN}\n"
        f"DALTON_RESEARCH_ADMIN_TOKEN={_TEST_ADMIN_TOKEN}\n"
        f"DALTON_RESEARCH_HOME={tmp_path / 'nonexistent-data-dir'}\n",
        encoding="utf-8",
    )
    repo_env = tmp_path / "repo.env"
    repo_env.write_text("DALTON_PROFILE=everflow\n", encoding="utf-8")
    gp_lock_dir = tmp_path / "gp-lock-dir"
    gp_tokens_file = gp_lock_dir / "guidepoint_mcp_tokens.json"

    monkeypatch.setenv("DALTON_RESEARCH_HOST_EXTRA_MODULES", "host_connectors")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH", str(runtime_dir))
    monkeypatch.setenv("GUIDEPOINT_TOKENS_FILE", str(gp_tokens_file))

    mock_create_app = create_autospec(rh_main.create_app, spec_set=True)
    mock_uvicorn_run = create_autospec(rh_main.uvicorn.run, spec_set=True)
    mock_socket_connect = create_autospec(socket.create_connection, spec_set=True)
    monkeypatch.setattr(rh_main, "create_app", mock_create_app)
    monkeypatch.setattr(rh_main.uvicorn, "run", mock_uvicorn_run)
    monkeypatch.setattr(socket, "create_connection", mock_socket_connect)

    # main() loads the env files into os.environ (setdefault); restore it so the admin/host
    # tokens and DALTON_PROFILE do not leak into later tests in the same worker.
    saved_environ = dict(os.environ)
    try:
        rc = rh_main.main(
            [
                "--env-file",
                str(host_env),
                "--repo-env-file",
                str(repo_env),
                "--self-test",
            ]
        )
    finally:
        os.environ.clear()
        os.environ.update(saved_environ)
    assert rc == 0
    assert "host_connectors" in sys.modules
    mock_create_app.assert_not_called()
    mock_uvicorn_run.assert_not_called()
    mock_socket_connect.assert_not_called()
    assert not (tmp_path / "nonexistent-data-dir").exists()
    assert not gp_lock_dir.exists()

    # Subprocess check via deploy_main.sh run_research_host_self_test under bash -euo pipefail
    # using a rendered production plist template and clean temporary checkout copy to verify
    # -B leaves zero __pycache__ / .pyc files behind.
    stage_repo = tmp_path / "stage_checkout"
    (stage_repo / "src/dalton").mkdir(parents=True)
    (stage_repo / "scripts/dalton").mkdir(parents=True)
    ignore_pyc = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
    shutil.copytree(_REPO_ROOT / "src/dalton/research_host", stage_repo / "src/dalton/research_host", ignore=ignore_pyc)
    shutil.copytree(
        _REPO_ROOT / "src/dalton/transcription_service",
        stage_repo / "src/dalton/transcription_service",
        ignore=ignore_pyc,
    )
    shutil.copytree(
        _REPO_ROOT / "scripts/dalton/research_runtime",
        stage_repo / "scripts/dalton/research_runtime",
        ignore=ignore_pyc,
    )
    for fname in ("__init__.py", "capabilities.py", "config_env.py", "profile.py", "sandbox_caller_identity.py", "uvicorn_runtime.py"):
        src_f = _REPO_ROOT / "src/dalton" / fname
        if src_f.is_file():
            shutil.copy2(src_f, stage_repo / "src/dalton" / fname)
    (stage_repo / "src/__init__.py").write_text("")
    for py_f in (_REPO_ROOT / "scripts/dalton").glob("*.py"):
        shutil.copy2(py_f, stage_repo / "scripts/dalton" / py_f.name)
    shutil.copy2(repo_env, stage_repo / ".env")

    iso_home = tmp_path / "iso_home"
    iso_home.mkdir()
    bridge_env = iso_home / "bridge.env"
    bridge_env.write_text(f"DALTON_BRIDGE_TOKEN={_TEST_BRIDGE_TOKEN}\n", encoding="utf-8")

    # Render sanitized production plists from real templates (pointing interpreter to the real
    # venv python with pyvenv.cfg intact, and PYTHONPATH/code/workdir to clean stage_repo).
    host_tpl = (_REPO_ROOT / "scripts/dalton/launchd/com.dalton.research-host.plist.template").read_text(encoding="utf-8")
    rendered_host_plist = tmp_path / "com.dalton.research-host.plist"
    rendered_host_plist.write_text(
        host_tpl.replace("__PYTHON_BIN__", str(sys.executable))
        .replace("__RESEARCH_HOST_ENV_FILE__", str(host_env))
        .replace("__REPO_ENV_FILE__", str(stage_repo / ".env"))
        .replace("__REPO__", str(stage_repo))
        .replace("__HOME__", str(iso_home))
        .replace("__RESEARCH_CODE__", str(stage_repo / "scripts/dalton/research_runtime"))
        .replace("__RESEARCH_HOME__", str(iso_home / "research-data"))
        .replace("__GUIDEPOINT_OWNERSHIP_FILE__", str(iso_home / "handoff-journal.json"))
        .replace("__GUIDEPOINT_TOKENS_FILE__", str(iso_home / "gp-tokens.json"))
        .replace("__LOG_DIR__", str(iso_home / "logs")),
        encoding="utf-8",
    )

    bridge_tpl = (_REPO_ROOT / "scripts/dalton/launchd/com.dalton.researchdata-bridge.plist.template").read_text(
        encoding="utf-8"
    )
    rendered_bridge_plist = tmp_path / "com.dalton.researchdata-bridge.plist"
    rendered_bridge_plist.write_text(
        bridge_tpl.replace("__PYTHON_BIN__", str(sys.executable))
        .replace("__REPO_ROOT__", str(stage_repo))
        .replace("__RESEARCH_CODE__", str(stage_repo / "scripts/dalton/research_runtime"))
        .replace("__RESEARCH_HOME__", str(iso_home / "research-data"))
        .replace("__REPO_ENV_FILE__", str(stage_repo / ".env"))
        .replace("__GUIDEPOINT_OWNERSHIP_FILE__", str(iso_home / "handoff-journal.json"))
        .replace("__HOME__", str(iso_home)),
        encoding="utf-8",
    )
    # Point bridge plist DALTON_BRIDGE_ENV_FILE to our isolated bridge.env
    with rendered_bridge_plist.open("rb") as fh:
        bp_data = plistlib.load(fh)
    bp_data["EnvironmentVariables"]["DALTON_BRIDGE_ENV_FILE"] = str(bridge_env)
    with rendered_bridge_plist.open("wb") as fh:
        plistlib.dump(bp_data, fh)

    venv_bin = str(Path(sys.executable).parent)
    proc = subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-c",
            f'source "{_DEPLOY_SCRIPT}" && run_research_host_self_test && run_bridge_self_test',
        ],
        env={
            "PATH": f"{venv_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "HOME": str(iso_home),
            "DALTON_DEPLOY_LIB_ONLY": "1",
            "DALTON_REPO_ROOT": str(stage_repo),
            "DALTON_RESEARCH_HOST_PLIST_FILE": str(rendered_host_plist),
            "DALTON_BRIDGE_PLIST_FILE": str(rendered_bridge_plist),
            "DALTON_RESEARCH_HOST_ENV_FILE": str(host_env),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "research-host pre-deploy self-test ok" in proc.stdout
    assert "researchdata-bridge pre-deploy self-test ok" in proc.stdout
    assert _TEST_ADMIN_TOKEN not in (proc.stdout + proc.stderr)
    assert _TEST_HOST_TOKEN not in (proc.stdout + proc.stderr)
    assert _TEST_BRIDGE_TOKEN not in (proc.stdout + proc.stderr)

    # Zero __pycache__ dirs or .pyc files written anywhere in stage_repo
    pycache_hits = list(stage_repo.rglob("__pycache__")) + list(stage_repo.rglob("*.pyc"))
    assert pycache_hits == [], f"Self-test wrote bytecode into checkout: {pycache_hits}"
    # No data or lock files written under isolated HOME besides bridge.env
    assert sorted(p.name for p in iso_home.iterdir()) == ["bridge.env"]


def test_bridge_rechecks_backend_idle_after_host_and_bridge_ready_before_restarting_backend(
    tmp_path: Path,
) -> None:
    """With --bridge, after both research-host and researchdata-bridge are ready and BEFORE
    touching backend/crawler, deploy re-checks backend idle via wait_backend_idle.sh:
    Case 1: work starts during --bridge wait, wait_backend_idle.sh drains it, then backend restarts.
    Case 2: work stays busy (wait_backend_idle.sh fails) -> reverts without restarting backend."""
    # Case 1: busy after bridge ready -> wait_backend_idle runs before docker restart backend
    c1 = tmp_path / "busy_then_idle"
    c1.mkdir()
    ctx1 = _setup_bridge_deploy_env(
        c1,
        research_host_loaded=True,
        busy_after_bridge=True,
        wait_idle_fail_after_bridge=False,
    )
    res1 = _run_deploy(ctx1, c1, args=["--bridge", "--wait-full-idle"])
    assert res1.returncode == 0, res1.stdout + res1.stderr
    assert "work started during research-host/bridge restart; waiting for idle again" in res1.stdout

    events1 = Path(ctx1["events_trace"]).read_text().splitlines()
    idx_bridge_hz = events1.index("curl:bridge_healthz:#1:try1")
    idx_post_busy = events1.index("busy_check:post_bridge")
    idx_wait_idle_post = events1.index("wait_backend_idle:post_bridge")
    idx_backend_restart = next(i for i, e in enumerate(events1) if e.startswith("docker:restart"))
    assert idx_bridge_hz < idx_post_busy < idx_wait_idle_post < idx_backend_restart, (
        f"Expected post-bridge idle check before backend restart: {events1}"
    )

    # Case 2: stays busy after bridge ready -> reverts without touching backend
    c2 = tmp_path / "still_busy"
    c2.mkdir()
    ctx2 = _setup_bridge_deploy_env(
        c2,
        research_host_loaded=True,
        busy_after_bridge=True,
        wait_idle_fail_after_bridge=True,
    )
    res2 = _run_deploy(ctx2, c2, args=["--bridge", "--wait-full-idle"])
    assert res2.returncode != 0
    assert "still busy after research-host/bridge restart: reverting (backend not restarted)" in res2.stdout
    assert subprocess.check_output(["git", "-C", str(ctx2["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx2["v1"]
    events2 = Path(ctx2["events_trace"]).read_text().splitlines()
    assert not any(e.startswith("docker:restart") or e.startswith("docker:compose_up") for e in events2)


def test_research_host_kickstart_failure_or_unchanged_pid_undrains_live_old_process(
    tmp_path: Path,
) -> None:
    """Separates 'restart initiated' from 'process replaced':
    Case 1: launchctl kickstart fails while old PID is still alive (including under migration
            protection) -> restores drain=false and verifies /healthz without revert kickstart.
    Case 2: launchctl kickstart returns 0 but PID does not change -> detects PID unchanged,
            fails deploy, restores drain=false and verifies /healthz."""
    # Case 1: kickstart fails while old PID is alive, even with migration change blocking git reset
    c1 = tmp_path / "kickstart_fail_migrating"
    c1.mkdir()
    ctx1 = _setup_bridge_deploy_env(
        c1,
        research_host_loaded=True,
        host_kickstart_fail=True,
        with_migration_change=True,
    )
    res1 = _run_deploy(ctx1, c1, args=["--bridge"])
    assert res1.returncode != 0
    _assert_no_test_tokens(res1)
    assert "research-host kickstart failed" in res1.stderr
    assert "research-host undrained and accepting requests" in res1.stdout
    assert "research_host_restart_initiated=1" in res1.stdout
    assert "research_host_replaced=0" in res1.stdout
    assert "AUTO-REVERT ABORTED" in res1.stdout

    events1 = Path(ctx1["events_trace"]).read_text().splitlines()
    idx_ks1 = events1.index("launchctl:kickstart:research-host:#1")
    idx_undrain = events1.index("curl:research_host_undrain_post")
    idx_hz_after_undrain = next(i for i, e in enumerate(events1) if i > idx_undrain and e == "curl:research_host_healthz")
    assert idx_ks1 < idx_undrain < idx_hz_after_undrain
    assert "launchctl:kickstart:research-host:#2" not in events1
    assert not any(e.startswith("docker:restart") for e in events1)

    # Case 2: kickstart exits 0 but PID does NOT change -> detects unreplaced old process & undrains
    c2 = tmp_path / "pid_unchanged"
    c2.mkdir()
    ctx2 = _setup_bridge_deploy_env(
        c2,
        research_host_loaded=True,
        host_kickstart_no_pid_change=True,
    )
    res2 = _run_deploy(ctx2, c2, args=["--bridge"])
    assert res2.returncode != 0
    _assert_no_test_tokens(res2)
    assert "process PID did not change" in res2.stderr
    assert "research-host undrained and accepting requests" in res2.stdout
    assert "research_host_restart_initiated=1" in res2.stdout
    assert "research_host_replaced=0" in res2.stdout
    assert subprocess.check_output(["git", "-C", str(ctx2["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx2["v1"]

    events2 = Path(ctx2["events_trace"]).read_text().splitlines()
    idx_ks2 = events2.index("launchctl:kickstart:research-host:#1")
    idx_undrain2 = events2.index("curl:research_host_undrain_post")
    idx_hz2 = next(i for i, e in enumerate(events2) if i > idx_undrain2 and e == "curl:research_host_healthz")
    assert idx_ks2 < idx_undrain2 < idx_hz2
    assert "launchctl:kickstart:research-host:#2" not in events2


def test_launchagent_relative_paths_tilde_home_and_bridge_literal_dollar_secret_redaction(
    tmp_path: Path,
) -> None:
    """Self-test, admin token loading, and secret redaction resolve relative paths under
    plist WorkingDirectory, expand ~ under plist HOME, and use each service's native config
    loader (research_host's real load_shared_and_host_env dotenv loader vs researchdata_bridge's
    real KEY=VALUE _read_env_file_dict preserving literal ${...})."""
    # Build a clean temporary checkout containing real research_host & researchdata_bridge loaders
    stage_repo = tmp_path / "stage_repo"
    (stage_repo / "src/dalton").mkdir(parents=True)
    (stage_repo / "scripts/dalton").mkdir(parents=True)
    ignore_pyc = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
    shutil.copytree(_REPO_ROOT / "src/dalton/research_host", stage_repo / "src/dalton/research_host", ignore=ignore_pyc)
    shutil.copytree(
        _REPO_ROOT / "src/dalton/transcription_service",
        stage_repo / "src/dalton/transcription_service",
        ignore=ignore_pyc,
    )
    shutil.copytree(
        _REPO_ROOT / "scripts/dalton/research_runtime",
        stage_repo / "scripts/dalton/research_runtime",
        ignore=ignore_pyc,
    )
    for fname in ("__init__.py", "capabilities.py", "config_env.py", "profile.py", "sandbox_caller_identity.py", "uvicorn_runtime.py"):
        src_f = _REPO_ROOT / "src/dalton" / fname
        if src_f.is_file():
            shutil.copy2(src_f, stage_repo / "src/dalton" / fname)
    (stage_repo / "src/__init__.py").write_text("")
    for py_f in (_REPO_ROOT / "scripts/dalton").glob("*.py"):
        shutil.copy2(py_f, stage_repo / "scripts/dalton" / py_f.name)

    caller_home = tmp_path / "caller_home"
    caller_home.mkdir()
    plist_home = tmp_path / "plist_home"
    plist_home.mkdir()
    svc_workdir = tmp_path / "svc_workdir"
    (svc_workdir / "conf").mkdir(parents=True)
    (tmp_path / "shared.env").write_text("DALTON_PROFILE=everflow\nSHARED_PREFIX=relPref\n", encoding="utf-8")

    # Case 1: relative --env-file and --repo-env-file resolved under plist WorkingDirectory using real research_host loader
    rel_admin_tok = "rel-workdir-admin-secret-77889900"
    (svc_workdir / "conf/host.env").write_text(
        f'DALTON_RESEARCH_ADMIN_TOKEN="${{SHARED_PREFIX}}_{rel_admin_tok}" # inline comment\n'
        f"DALTON_RESEARCH_HOST_TOKEN=rel-host-token-112233\n",
        encoding="utf-8",
    )
    # Decoy file under repo root that MUST NOT be read when WorkingDirectory is svc_workdir
    (stage_repo / "conf").mkdir(parents=True)
    (stage_repo / "conf/host.env").write_text("DALTON_RESEARCH_ADMIN_TOKEN=WRONG-REPO-TOKEN\n", encoding="utf-8")

    rel_host_plist = tmp_path / "rel-host.plist"
    _write_plist(
        rel_host_plist,
        {
            "Label": "com.dalton.research-host",
            "WorkingDirectory": str(svc_workdir),
            "ProgramArguments": [
                str(sys.executable),
                "-m",
                "src.dalton.research_host",
                "--env-file",
                "conf/host.env",
                "--repo-env-file",
                "../shared.env",
            ],
            "EnvironmentVariables": {
                "HOME": str(plist_home),
                "PYTHONPATH": f"{stage_repo}/src:{stage_repo}",
                "DALTON_RESEARCH_HOST_EXTRA_MODULES": "host_connectors",
                "DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH": str(stage_repo / "scripts/dalton/research_runtime"),
            },
        },
    )

    venv_bin = str(Path(sys.executable).parent)
    base_env = {
        "PATH": f"{venv_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(caller_home),
        "DALTON_DEPLOY_LIB_ONLY": "1",
        "DALTON_REPO_ROOT": str(stage_repo),
        "DALTON_RESEARCH_HOST_PLIST_FILE": str(rel_host_plist),
    }
    res_rel = subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-c",
            f'source "{_DEPLOY_SCRIPT}" && run_research_host_self_test && tok=$(_read_research_host_admin_token) && printf "TOK=%s\\n" "$tok"',
        ],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_rel.returncode == 0, res_rel.stdout + res_rel.stderr
    assert "research-host pre-deploy self-test ok" in res_rel.stdout
    assert f"TOK=relPref_{rel_admin_tok}" in res_rel.stdout

    # Case 2: ~ paths expanded under plist EnvironmentVariables["HOME"] (NOT caller HOME)
    tilde_admin_tok = "tilde-plist-home-admin-secret-445566"
    (plist_home / "custom").mkdir(parents=True)
    (plist_home / "custom/host.env").write_text(
        f'DALTON_RESEARCH_ADMIN_TOKEN="{tilde_admin_tok}"\n',
        encoding="utf-8",
    )
    # Decoy under caller_home that MUST NOT be used
    (caller_home / "custom").mkdir(parents=True)
    (caller_home / "custom/host.env").write_text(
        'DALTON_RESEARCH_ADMIN_TOKEN="WRONG-CALLER-HOME-TOKEN"\n',
        encoding="utf-8",
    )
    tilde_host_plist = tmp_path / "tilde-host.plist"
    _write_plist(
        tilde_host_plist,
        {
            "Label": "com.dalton.research-host",
            "WorkingDirectory": str(svc_workdir),
            "ProgramArguments": [
                str(sys.executable),
                "-m",
                "src.dalton.research_host",
                "--env-file",
                "~/custom/host.env",
                "--repo-env-file",
                "../shared.env",
            ],
            "EnvironmentVariables": {
                "HOME": str(plist_home),
                "PYTHONPATH": f"{stage_repo}/src:{stage_repo}",
                "DALTON_RESEARCH_HOST_EXTRA_MODULES": "host_connectors",
                "DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH": str(stage_repo / "scripts/dalton/research_runtime"),
            },
        },
    )
    res_tilde = subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-c",
            f'source "{_DEPLOY_SCRIPT}" && run_research_host_self_test && tok=$(_read_research_host_admin_token) && printf "TOK=%s\\n" "$tok"',
        ],
        env={**base_env, "DALTON_RESEARCH_HOST_PLIST_FILE": str(tilde_host_plist)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_tilde.returncode == 0, res_tilde.stdout + res_tilde.stderr
    assert f"TOK={tilde_admin_tok}" in res_tilde.stdout

    # Case 3: Bridge env with literal ${...} token loaded through REAL BridgeConfig()
    # under plist HOME (~) and WorkingDirectory; failing self-test emits cfg.token bare
    # and deploy_main.sh (sharing resolve_bridge_env_file_path) masks it completely.
    literal_dollar_token = "br_${LITERAL_KEEP}_secret9988"
    (plist_home / "bridge-cfg").mkdir(parents=True)
    (plist_home / "bridge-cfg/bridge.env").write_text(
        f"DALTON_BRIDGE_TOKEN={literal_dollar_token}\n",
        encoding="utf-8",
    )
    # Create a tiny failing runner that instantiates REAL BridgeConfig() & prints cfg.token bare
    failing_bridge_runner = tmp_path / "fail_bridge_runner.py"
    failing_bridge_runner.write_text(
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('real_bridge', {str(stage_repo / 'scripts/dalton/researchdata_bridge.py')!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "cfg = mod.BridgeConfig()\n"
        "assert cfg.token == " + repr(literal_dollar_token) + ", f'unexpected cfg.token={cfg.token!r}'\n"
        "print('bridge-fatal-crash ' + cfg.token, file=sys.stderr)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    bridge_plist = tmp_path / "bridge-literal.plist"
    _write_plist(
        bridge_plist,
        {
            "Label": "com.dalton.researchdata-bridge",
            "WorkingDirectory": str(svc_workdir),
            "ProgramArguments": [str(sys.executable), str(failing_bridge_runner)],
            "EnvironmentVariables": {
                "HOME": str(plist_home),
                "PYTHONPATH": f"{stage_repo}/src:{stage_repo}",
                "DALTON_BRIDGE_ENV_FILE": "~/bridge-cfg/bridge.env",
            },
        },
    )
    res_bridge_redact = subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-c",
            f'source "{_DEPLOY_SCRIPT}" && run_bridge_self_test',
        ],
        env={**base_env, "DALTON_BRIDGE_PLIST_FILE": str(bridge_plist)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_bridge_redact.returncode != 0
    assert literal_dollar_token not in (res_bridge_redact.stdout + res_bridge_redact.stderr)
    assert "bridge-fatal-crash [REDACTED]" in res_bridge_redact.stderr


def test_guidepoint_ownership_pinned_before_restart_and_fails_closed_when_unconfirmable(
    tmp_path: Path,
) -> None:
    """Guidepoint ownership hardening:
    Case 1: Production checkout (host_connectors present) with missing/corrupt handoff-journal.json
            aborts BEFORE draining or kickstarting research-host.
    Case 2: Ownership confirmed as research_host_8951 before restart; journal vanishes during forward
            restart and restarted host falls back to standby/legacy_proxy_8943 -> pinned owner STILL rejects it.
    Case 3: Forward succeeds with lock held, backend health fails triggering revert, and journal vanishes
            during revert so reverted host starts in standby -> pinned owner STILL rejects it on revert."""
    standby_fallback_body = json.dumps(
        {
            "ok": True,
            "draining": False,
            "in_flight": 0,
            "probes": {
                "guidepoint": {
                    "owner_lock_held": False,
                    "standby": True,
                    "target_owner": "legacy_proxy_8943",
                }
            },
        }
    )
    active_lock_body = json.dumps(
        {
            "ok": True,
            "draining": False,
            "in_flight": 0,
            "probes": {
                "guidepoint": {
                    "owner_lock_held": True,
                    "standby": False,
                    "target_owner": "research_host_8951",
                }
            },
        }
    )

    # Case 1a: corrupt handoff-journal.json -> fails closed at startup cutover guard BEFORE drain/kickstart
    c1 = tmp_path / "corrupt_before_restart"
    c1.mkdir()
    ctx1 = _setup_bridge_deploy_env(
        c1,
        research_host_loaded=True,
        create_host_connectors_dir=True,
        corrupt_handoff_journal=True,
    )
    res1 = _run_deploy(ctx1, c1, args=["--bridge"])
    assert res1.returncode != 0
    assert "handoff-journal.json unreadable" in res1.stderr
    events1_path = Path(ctx1["events_trace"])
    events1 = events1_path.read_text().splitlines() if events1_path.exists() else []
    assert not any("drain" in e for e in events1), f"Should not drain when journal corrupt: {events1}"
    assert not any("kickstart:research-host" in e for e in events1), f"Should not kickstart: {events1}"
    assert not any(e.startswith("docker:restart") for e in events1)

    # Case 1b: missing handoff-journal.json on production checkout -> aborts in Guidepoint ownership pin BEFORE drain or kickstart
    c1b = tmp_path / "missing_before_restart"
    c1b.mkdir()
    ctx1b = _setup_bridge_deploy_env(
        c1b,
        research_host_loaded=True,
        create_host_connectors_dir=True,
        handoff_target_owner=None,
    )
    res1b = _run_deploy(ctx1b, c1b, args=["--bridge"])
    assert res1b.returncode != 0
    assert "cannot confirm expected Guidepoint ownership before restarting research-host" in res1b.stderr
    events1b = Path(ctx1b["events_trace"]).read_text().splitlines()
    assert not any("drain" in e for e in events1b), f"Should not drain when ownership unconfirmable: {events1b}"
    assert not any("kickstart:research-host" in e for e in events1b), f"Should not kickstart: {events1b}"
    assert not any(e.startswith("docker:restart") for e in events1b)

    # Case 2: journal confirmed as research_host_8951 before restart, vanishes during forward kickstart
    c2 = tmp_path / "vanish_on_forward"
    c2.mkdir()
    ctx2 = _setup_bridge_deploy_env(
        c2,
        research_host_loaded=True,
        handoff_target_owner="research_host_8951",
        corrupt_journal_on_host_ks_num=1,
        research_host_healthz_json=active_lock_body,
        research_host_healthz_after_ks_json=standby_fallback_body,
        research_host_healthz_revert_json=active_lock_body,
    )
    res2 = _run_deploy(ctx2, c2, args=["--bridge"])
    assert res2.returncode != 0
    assert "research-host health check failed" in res2.stderr
    assert subprocess.check_output(["git", "-C", str(ctx2["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx2["v1"]

    # Case 3: forward succeeds, backend health fails -> revert; journal vanishes during revert kickstart
    c3 = tmp_path / "vanish_on_revert"
    c3.mkdir()
    ctx3 = _setup_bridge_deploy_env(
        c3,
        research_host_loaded=True,
        handoff_target_owner="research_host_8951",
        backend_health_fail=True,
        corrupt_journal_on_host_ks_num=2,
        research_host_healthz_json=active_lock_body,
        research_host_healthz_after_ks_json=active_lock_body,
        research_host_healthz_revert_json=standby_fallback_body,
    )
    res3 = _run_deploy(ctx3, c3, args=["--bridge"])
    assert res3.returncode != 0
    assert "POST-REVERT CHECK: research-host health FAILED" in res3.stdout
    assert "research_host_health" in res3.stdout


def test_bridge_health_rejects_http_200_ok_true_when_mcp_init_failed_server_version_unknown(
    tmp_path: Path,
) -> None:
    """When researchdata-bridge /healthz returns HTTP 200 with ok:true and server_version:'unknown'
    (MCP initialization failed), wait_bridge_health rejects it and deploy reverts without restarting backend."""
    ctx = _setup_bridge_deploy_env(
        tmp_path,
        research_host_loaded=False,
        bridge_healthz_uninitialized=True,
    )
    res = _run_deploy(ctx, tmp_path, args=["--bridge"])
    assert res.returncode != 0
    assert "bridge health: failed" in res.stdout
    assert "researchdata-bridge health check failed: reverting" in res.stderr
    assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v1"]
    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert not any(e.startswith("docker:restart") or e.startswith("docker:compose_up") for e in events)


def test_research_host_pid_temporarily_missing_then_appears_and_permanently_missing_undrains(
    tmp_path: Path,
) -> None:
    """PID replacement confirmation and drain=false recovery when launchctl PID is missing:
    Case 1: kickstart exits 0, launchctl print/list temporarily omits PID for 2 polls, then
            returns new PID -> waits within budget, confirms replaced=1, and succeeds.
    Case 2: kickstart exits 0, launchctl print/list never returns a PID within budget while
            old process stays draining on :8951 (under migration protection) -> marks unknown
            (NOT replaced), queries /admin/drain, sends drain:false, verifies /healthz, and
            never calls revert kickstart.
    Case 3: kickstart exits non-zero AND launchctl print/list has no PID while old process
            stays draining on :8951 (under migration protection) -> marks unknown (NOT replaced),
            sends drain:false, verifies /healthz, and never calls revert kickstart."""
    # Case 1: PID missing for 2 polls after kickstart, appears on poll 3 -> succeeds
    c1 = tmp_path / "pid_temp_missing_ok"
    c1.mkdir()
    ctx1 = _setup_bridge_deploy_env(
        c1,
        research_host_loaded=True,
        host_pid_missing_after_ks_polls=2,
        bridge_clock_step_s=1,
    )
    res1 = _run_deploy(ctx1, c1, args=["--bridge"])
    assert res1.returncode == 0, res1.stdout + res1.stderr
    assert "research_host_replaced=1" in res1.stdout
    assert "research_host_replacement_state=replaced" in res1.stdout

    # Case 2: kickstart returns 0, PID stays missing while :8951/admin/drain shows draining=true
    c2 = tmp_path / "pid_missing_ks0_migrating"
    c2.mkdir()
    ctx2 = _setup_bridge_deploy_env(
        c2,
        research_host_loaded=True,
        host_pid_missing_after_ks_polls=99,
        host_pid_missing_keep_draining=True,
        with_migration_change=True,
        bridge_clock_step_s=1,
    )
    res2 = _run_deploy(ctx2, c2, args=["--bridge"])
    assert res2.returncode != 0
    _assert_no_test_tokens(res2)
    assert "could not confirm a new PID" in res2.stderr
    assert "state=unknown" in res2.stderr
    assert "research_host_replaced=0" in res2.stdout
    assert "research_host_replacement_state=unknown" in res2.stdout
    assert "research-host undrained and accepting requests" in res2.stdout
    assert "AUTO-REVERT ABORTED" in res2.stdout
    assert Path(ctx2["drain_state_file"]).read_text().strip() == "0"
    events2 = Path(ctx2["events_trace"]).read_text().splitlines()
    idx_ks2 = events2.index("launchctl:kickstart:research-host:#1")
    idx_undrain2 = events2.index("curl:research_host_undrain_post")
    idx_hz2 = next(i for i, e in enumerate(events2) if i > idx_undrain2 and e == "curl:research_host_healthz")
    assert idx_ks2 < idx_undrain2 < idx_hz2
    assert "launchctl:kickstart:research-host:#2" not in events2

    # Case 3: kickstart fails AND PID is unqueryable while :8951/admin/drain shows draining=true
    c3 = tmp_path / "pid_missing_ks_fail_migrating"
    c3.mkdir()
    ctx3 = _setup_bridge_deploy_env(
        c3,
        research_host_loaded=True,
        host_kickstart_fail=True,
        host_pid_missing_after_ks_polls=99,
        with_migration_change=True,
        bridge_clock_step_s=1,
    )
    res3 = _run_deploy(ctx3, c3, args=["--bridge"])
    assert res3.returncode != 0
    _assert_no_test_tokens(res3)
    assert "research-host kickstart failed" in res3.stderr
    assert "replaced=0, state=unknown" in res3.stderr
    assert "research_host_replaced=0" in res3.stdout
    assert "research_host_replacement_state=unknown" in res3.stdout
    assert "research-host undrained and accepting requests" in res3.stdout
    assert Path(ctx3["drain_state_file"]).read_text().strip() == "0"
    events3 = Path(ctx3["events_trace"]).read_text().splitlines()
    assert "curl:research_host_undrain_post" in events3
    assert "launchctl:kickstart:research-host:#2" not in events3


def test_real_bridge_config_expands_tilde_with_process_home_and_preserves_literal_dollar_token(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Real BridgeConfig and resolve_bridge_env_file_path expand ~ in DALTON_BRIDGE_ENV_FILE
    using the process HOME and preserve literal ${...} tokens via KEY=VALUE loading."""
    import importlib.util

    bridge_path = _REPO_ROOT / "scripts/dalton/researchdata_bridge.py"
    spec = importlib.util.spec_from_file_location("_test_real_bridge_cfg_mod", bridge_path)
    assert spec is not None and spec.loader is not None
    bridge_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge_mod)

    proc_home = tmp_path / "proc_home"
    other_home = tmp_path / "other_home"
    (proc_home / "bridge-cfg").mkdir(parents=True)
    (other_home / "bridge-cfg").mkdir(parents=True)

    expected_token = "br_${KEEP_LITERAL}_tok5566"
    (proc_home / "bridge-cfg/bridge.env").write_text(
        f"DALTON_BRIDGE_TOKEN={expected_token}\n"
        f"DALTON_BRIDGE_ADMIN_TOKEN=adm_${{ALSO_LITERAL}}_7788\n",
        encoding="utf-8",
    )
    (other_home / "bridge-cfg/bridge.env").write_text(
        "DALTON_BRIDGE_TOKEN=WRONG_OTHER_HOME_TOKEN\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("HOME", str(proc_home))
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", "~/bridge-cfg/bridge.env")
    # Ensure BridgeConfig().setdefault(...) writes to os.environ are always restored on teardown.
    monkeypatch.setenv("DALTON_BRIDGE_TOKEN", "")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "")
    monkeypatch.delenv("DALTON_BRIDGE_TOKEN", raising=False)
    monkeypatch.delenv("DALTON_BRIDGE_ADMIN_TOKEN", raising=False)

    resolved = bridge_mod.resolve_bridge_env_file_path(environ=os.environ)
    assert resolved == Path(os.path.abspath(str(proc_home / "bridge-cfg/bridge.env")))

    cfg = bridge_mod.BridgeConfig()
    assert cfg.env_path == resolved
    assert cfg.token == expected_token
    assert cfg.admin_token == "adm_${ALSO_LITERAL}_7788"


def test_guidepoint_ownership_legacy_proxy_forward_and_revert_checks(tmp_path: Path) -> None:
    """When expected Guidepoint ownership is pinned to legacy_proxy_8943:
    Case 1 (forward positive): /healthz reports target_owner=legacy_proxy_8943, owner_lock_held=false,
            standby=true -> deploy succeeds.
    Case 2 (forward reject - wrong owner/lock held): after kickstart /healthz reports
            research_host_8951 with owner_lock_held=true, standby=false -> rejected & reverted.
    Case 3 (forward reject - missing Guidepoint probe): after kickstart /healthz lacks
            probes.guidepoint -> rejected & reverted.
    Case 4 (revert positive): forward succeeds with legacy_proxy_8943 standby, backend fails ->
            reverted host returns legacy_proxy_8943 standby -> POST-REVERT research-host health OK.
    Case 5 (revert reject): forward succeeds with legacy_proxy_8943 standby, backend fails ->
            reverted host returns research_host_8951 lock held (or missing probe) ->
            POST-REVERT research-host health FAILED."""
    legacy_standby_body = json.dumps(
        {
            "ok": True,
            "draining": False,
            "in_flight": 0,
            "probes": {
                "guidepoint": {
                    "owner_lock_held": False,
                    "standby": True,
                    "target_owner": "legacy_proxy_8943",
                }
            },
        }
    )
    host_locked_body = json.dumps(
        {
            "ok": True,
            "draining": False,
            "in_flight": 0,
            "probes": {
                "guidepoint": {
                    "owner_lock_held": True,
                    "standby": False,
                    "target_owner": "research_host_8951",
                }
            },
        }
    )
    missing_probe_body = json.dumps({"ok": True, "draining": False, "in_flight": 0, "probes": {}})

    # Case 1: forward positive
    c1 = tmp_path / "legacy_fwd_ok"
    c1.mkdir()
    ctx1 = _setup_bridge_deploy_env(
        c1,
        research_host_loaded=True,
        handoff_target_owner="legacy_proxy_8943",
        research_host_healthz_json=legacy_standby_body,
        research_host_healthz_after_ks_json=legacy_standby_body,
    )
    res1 = _run_deploy(ctx1, c1, args=["--bridge"])
    assert res1.returncode == 0, res1.stdout + res1.stderr
    assert "expected_guidepoint_owner=legacy_proxy_8943" in res1.stdout
    assert "research-host health ok" in res1.stdout

    # Case 2: forward reject when restarted host reports research_host_8951 + owner_lock_held=true
    c2 = tmp_path / "legacy_fwd_wrong_owner"
    c2.mkdir()
    ctx2 = _setup_bridge_deploy_env(
        c2,
        research_host_loaded=True,
        handoff_target_owner="legacy_proxy_8943",
        research_host_healthz_json=legacy_standby_body,
        research_host_healthz_after_ks_json=host_locked_body,
        research_host_healthz_revert_json=legacy_standby_body,
    )
    res2 = _run_deploy(ctx2, c2, args=["--bridge"])
    assert res2.returncode != 0
    assert "research-host health check failed" in res2.stderr
    assert "POST-REVERT CHECK: research-host health OK" in res2.stdout
    assert subprocess.check_output(["git", "-C", str(ctx2["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx2["v1"]

    # Case 3: forward reject when restarted host omits probes.guidepoint
    c3 = tmp_path / "legacy_fwd_missing_probe"
    c3.mkdir()
    ctx3 = _setup_bridge_deploy_env(
        c3,
        research_host_loaded=True,
        handoff_target_owner="legacy_proxy_8943",
        research_host_healthz_json=legacy_standby_body,
        research_host_healthz_after_ks_json=missing_probe_body,
        research_host_healthz_revert_json=legacy_standby_body,
    )
    res3 = _run_deploy(ctx3, c3, args=["--bridge"])
    assert res3.returncode != 0
    assert "research-host health check failed" in res3.stderr
    assert "POST-REVERT CHECK: research-host health OK" in res3.stdout

    # Case 4: revert positive for legacy_proxy_8943
    c4 = tmp_path / "legacy_rev_ok"
    c4.mkdir()
    ctx4 = _setup_bridge_deploy_env(
        c4,
        research_host_loaded=True,
        handoff_target_owner="legacy_proxy_8943",
        backend_health_fail=True,
        research_host_healthz_json=legacy_standby_body,
        research_host_healthz_after_ks_json=legacy_standby_body,
        research_host_healthz_revert_json=legacy_standby_body,
    )
    res4 = _run_deploy(ctx4, c4, args=["--bridge"])
    assert res4.returncode != 0
    assert "POST-REVERT CHECK: research-host health OK" in res4.stdout

    # Case 5: revert reject when reverted host switches to research_host_8951 or drops probe
    for sub, bad_revert_body in (("wrong_owner", host_locked_body), ("missing_probe", missing_probe_body)):
        c5 = tmp_path / f"legacy_rev_fail_{sub}"
        c5.mkdir()
        ctx5 = _setup_bridge_deploy_env(
            c5,
            research_host_loaded=True,
            handoff_target_owner="legacy_proxy_8943",
            backend_health_fail=True,
            research_host_healthz_json=legacy_standby_body,
            research_host_healthz_after_ks_json=legacy_standby_body,
            research_host_healthz_revert_json=bad_revert_body,
        )
        res5 = _run_deploy(ctx5, c5, args=["--bridge"])
        assert res5.returncode != 0
        assert "POST-REVERT CHECK: research-host health FAILED" in res5.stdout
        assert "research_host_health" in res5.stdout


def test_full_deploy_under_bash_x_never_leaks_compose_or_launchctl_tokens(tmp_path: Path) -> None:
    """Running the full deploy_main.sh --bridge --recreate entry point under `bash -x` never
    leaks INTERNAL_SERVICE_TOKEN from expanded Compose config (edge preflight or backend/crawler
    JSON check) or tokens injected in `launchctl print` output (research-host or pg-backup)."""
    compose_secret = "xtrace-compose-secret-tok-99441122"
    launchd_secret = "xtrace-launchd-print-secret-88330011"
    ctx = _setup_bridge_deploy_env(
        tmp_path,
        research_host_loaded=True,
        with_plists=True,
        compose_config_secret=compose_secret,
        launchctl_print_secret=launchd_secret,
        bridge_clock_step_s=1,
    )
    repo = Path(ctx["repo"])
    env = {
        "PATH": f"{ctx['fake_bin']}:/bin:/usr/bin",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "DALTON_REPO_ROOT": str(repo),
        "DALTON_PG_BACKUP_LOG": str(ctx["backup_log"]),
        "DALTON_PG_BASEBACKUP_LOG": str(ctx["basebackup_log"]),
        "DALTON_PG_BASEBACKUP_DETAIL_LOG": str(tmp_path / "pg-basebackup-detail.log"),
        "DALTON_PG_INCREMENTAL_BACKUP_SCRIPT": str(ctx["incr_script"]),
        "DALTON_DEPLOY_LOCK_FILE": str(ctx["lock_file"]),
        "DALTON_LAUNCH_AGENTS_DIR": str(ctx["launch_agents_dir"]),
        "DALTON_RESEARCH_HOST_ENV_FILE": str(ctx["host_env_file"]),
        "DALTON_ALEMBIC_QUERY_RETRY_DELAY_S": "0",
        "DALTON_BRIDGE_POLL_INTERVAL": "0",
        "DALTON_RESEARCH_HOST_POLL_INTERVAL": "0",
        "DALTON_RESEARCH_HOST_DRAIN_TIMEOUT": "30",
        "DALTON_RESEARCH_HOST_WAIT_TIMEOUT": "30",
        "DALTON_BRIDGE_WAIT_TIMEOUT": "30",
    }
    res = subprocess.run(
        ["bash", "-x", str(repo / "scripts/dalton/ops/prod/deploy_main.sh"), "--local-build", "--bridge", "--recreate"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "部署记录:" in res.stdout
    # Confirm bash -x actually traced execution
    assert "+ " in res.stderr
    combined = res.stdout + "\n" + res.stderr
    for secret in (
        compose_secret,
        launchd_secret,
        _TEST_ADMIN_TOKEN,
        _TEST_HOST_TOKEN,
        _TEST_BRIDGE_TOKEN,
        _TEST_REPO_SERVICE_TOKEN,
    ):
        assert secret not in combined, f"Token {secret!r} leaked into bash -x output!"


def test_research_host_tristate_drain_unknown_retries_and_records_undrain_failure(
    tmp_path: Path,
) -> None:
    """Tri-state drain check (draining / active / unknown) during failure recovery:
    Case 1 (transient unknown -> recovers): first 2 GET /admin/drain calls time out, 3rd returns
            draining=true -> bounded retry succeeds, sends drain=false, and verifies /healthz.
    Case 2 (persistent unknown on auto-revert): all GET /admin/drain calls time out through
            deadline -> records research_host_undrain in failed_steps and prints manual recovery
            command (undrain_research_host).
    Case 3 (persistent unknown on migrating deploy): prints manual recovery command with
            research_host_undrain in manual revert instructions."""
    # Case 1: transient unknown (2 timeouts) then draining=true -> undrains cleanly
    c1 = tmp_path / "transient_unknown_ok"
    c1.mkdir()
    ctx1 = _setup_bridge_deploy_env(
        c1,
        research_host_loaded=True,
        host_kickstart_fail=True,
        drain_get_fail_polls_after_ks=2,
        bridge_clock_step_s=1,
    )
    res1 = _run_deploy(
        ctx1,
        c1,
        args=["--bridge"],
        extra_env={"DALTON_RESEARCH_HOST_DRAIN_CHECK_TIMEOUT": "10"},
    )
    assert res1.returncode != 0
    _assert_no_test_tokens(res1)
    assert "research-host undrained and accepting requests" in res1.stdout
    assert "POST-REVERT REPORT: all revert steps passed" in res1.stdout
    assert Path(ctx1["drain_state_file"]).read_text().strip() == "0"
    events1 = Path(ctx1["events_trace"]).read_text().splitlines()
    assert "curl:research_host_drain_get:timeout#1" in events1
    assert "curl:research_host_drain_get:timeout#2" in events1
    assert "curl:research_host_undrain_post" in events1

    # Case 2: persistent unknown on auto-revert -> records research_host_undrain + recovery cmd
    c2 = tmp_path / "persistent_unknown_revert"
    c2.mkdir()
    ctx2 = _setup_bridge_deploy_env(
        c2,
        research_host_loaded=True,
        host_kickstart_fail=True,
        drain_get_fail_polls_after_ks=99,
        undrain_post_fail=True,
        bridge_clock_step_s=1,
    )
    res2 = _run_deploy(
        ctx2,
        c2,
        args=["--bridge"],
        extra_env={"DALTON_RESEARCH_HOST_DRAIN_CHECK_TIMEOUT": "3"},
    )
    assert res2.returncode != 0
    _assert_no_test_tokens(res2)
    assert "status remained unknown after 3s" in res2.stderr
    assert "POST-REVERT REPORT: FAILED" in res2.stdout
    assert "research_host_undrain" in res2.stdout
    assert "undrain_research_host" in res2.stdout
    events2 = Path(ctx2["events_trace"]).read_text().splitlines()
    assert "curl:research_host_drain_get:timeout#1" in events2
    assert "curl:research_host_drain_get:timeout#2" in events2
    # Unknown status still gets one drain=false attempt before giving up.
    assert "curl:research_host_undrain_post:timeout" in events2

    # Case 3: persistent unknown on migrating deploy -> manual instructions include recovery cmd
    c3 = tmp_path / "persistent_unknown_migrating"
    c3.mkdir()
    ctx3 = _setup_bridge_deploy_env(
        c3,
        research_host_loaded=True,
        host_kickstart_fail=True,
        drain_get_fail_polls_after_ks=99,
        undrain_post_fail=True,
        with_migration_change=True,
        bridge_clock_step_s=1,
    )
    res3 = _run_deploy(
        ctx3,
        c3,
        args=["--bridge"],
        extra_env={"DALTON_RESEARCH_HOST_DRAIN_CHECK_TIMEOUT": "3"},
    )
    assert res3.returncode != 0
    _assert_no_test_tokens(res3)
    assert "AUTO-REVERT ABORTED" in res3.stdout
    assert "research_host_undrain" in res3.stdout
    assert "undrain_research_host" in res3.stdout


def test_research_host_drain_status_unknown_still_sends_drain_false(tmp_path: Path) -> None:
    """GET /admin/drain keeps timing out, but POST drain=false works: the recovery sends it once
    after the status budget runs out and the old process accepts requests again."""
    ctx = _setup_bridge_deploy_env(
        tmp_path,
        research_host_loaded=True,
        host_kickstart_fail=True,
        drain_get_fail_polls_after_ks=99,
        bridge_clock_step_s=1,
    )
    res = _run_deploy(
        ctx,
        tmp_path,
        args=["--bridge"],
        extra_env={"DALTON_RESEARCH_HOST_DRAIN_CHECK_TIMEOUT": "3"},
    )
    assert res.returncode != 0
    _assert_no_test_tokens(res)
    assert "sending drain=false once anyway" in res.stdout
    assert "research-host undrained and accepting requests" in res.stdout
    assert "status remained unknown after 3s" not in res.stderr
    assert Path(ctx["drain_state_file"]).read_text().strip() == "0"
    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert "curl:research_host_drain_get:timeout#1" in events
    assert "curl:research_host_undrain_post" in events


def test_research_host_pid_poll_uses_deadline_observation_for_unknown_vs_unchanged(
    tmp_path: Path,
) -> None:
    """When PID polling sees the old PID on poll 1 and then cannot observe a PID through the
    deadline, it must report state=unknown (NOT unchanged). When the old PID is still observed
    at the deadline, it reports state=unchanged."""
    # Case 1: old PID on poll 1, then missing at deadline -> state=unknown
    c1 = tmp_path / "old_then_missing_unknown"
    c1.mkdir()
    ctx1 = _setup_bridge_deploy_env(
        c1,
        research_host_loaded=True,
        host_pid_old_then_missing_after_ks=True,
        bridge_clock_step_s=1,
    )
    res1 = _run_deploy(ctx1, c1, args=["--bridge"])
    assert res1.returncode != 0
    _assert_no_test_tokens(res1)
    assert "could not confirm a new PID" in res1.stderr
    assert "state=unknown" in res1.stderr
    assert "research_host_replacement_state=unknown" in res1.stdout
    assert "research_host_replaced=0" in res1.stdout
    assert "research-host undrained and accepting requests" in res1.stdout

    # Case 2: old PID observed steadily through deadline -> state=unchanged
    c2 = tmp_path / "steady_old_unchanged"
    c2.mkdir()
    ctx2 = _setup_bridge_deploy_env(
        c2,
        research_host_loaded=True,
        host_kickstart_no_pid_change=True,
        bridge_clock_step_s=1,
    )
    res2 = _run_deploy(ctx2, c2, args=["--bridge"])
    assert res2.returncode != 0
    _assert_no_test_tokens(res2)
    assert "process PID did not change" in res2.stderr
    assert "research_host_replacement_state=unchanged" in res2.stdout
    assert "research_host_replaced=0" in res2.stdout


def test_research_host_revert_confirms_pid_replacement_before_health_and_records_failure(
    tmp_path: Path,
) -> None:
    """On revert restart of research-host, deploy must confirm a new PID before running
    /healthz so a still-running new-version process is never mistaken for a healthy revert:
    Case 1: revert kickstart returns 0 with unchanged PID -> skips health check, records
            research_host_revert_pid in failed_steps.
    Case 2: revert kickstart returns 0 with missing/unknown PID -> skips health check, records
            research_host_revert_pid in failed_steps."""
    for sub, no_change, missing in (
        ("revert_pid_unchanged", True, False),
        ("revert_pid_unknown", False, True),
    ):
        cdir = tmp_path / sub
        cdir.mkdir()
        ctx = _setup_bridge_deploy_env(
            cdir,
            research_host_loaded=True,
            backend_health_fail=True,
            revert_host_kickstart_no_pid_change=no_change,
            revert_host_pid_missing=missing,
            bridge_clock_step_s=1,
        )
        res = _run_deploy(ctx, cdir, args=["--bridge"])
        assert res.returncode != 0
        _assert_no_test_tokens(res)
        assert "POST-REVERT CHECK: research-host health OK" not in res.stdout
        assert "POST-REVERT REPORT: FAILED" in res.stdout
        assert "research_host_revert_pid" in res.stdout
        if no_change:
            assert "revert kickstart returned 0 but process PID did not change" in res.stderr
        else:
            assert "revert kickstart returned 0 but could not confirm a new PID" in res.stderr


def test_wait_bridge_health_default_300s_override_and_30s_progress_logging(
    tmp_path: Path,
) -> None:
    """Verify BRIDGE_WAIT_TIMEOUT defaults to 300s (overrideable via DALTON_BRIDGE_WAIT_TIMEOUT)
    and wait_bridge_health prints progress every 30s while waiting."""
    deploy_sh = _REPO_ROOT / "scripts/dalton/ops/prod/deploy_main.sh"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    clock_file = tmp_path / "clock_s.txt"
    curl_count_file = tmp_path / "curl_count.txt"

    # Fake date advances by 10s per `date +%s` call after start so 30s progress intervals trigger fast.
    fake_date = bin_dir / "date"
    fake_date.write_text(
        f"""#!/usr/bin/env bash
if [ "$1" = "+%s" ]; then
  cur=1000
  if [ -f "{clock_file}" ]; then
    cur=$(cat "{clock_file}")
    cur=$((cur + 10))
  fi
  echo "$cur" > "{clock_file}"
  echo "$cur"
  exit 0
fi
exec /bin/date "$@"
""",
        encoding="utf-8",
    )
    fake_date.chmod(0o755)

    # Fake curl fails for the first 4 polls (80s virtual elapsed), then returns healthy JSON on poll 5.
    fake_curl = bin_dir / "curl"
    fake_curl.write_text(
        f"""#!/usr/bin/env bash
n=0
if [ -f "{curl_count_file}" ]; then
  n=$(cat "{curl_count_file}")
fi
n=$((n + 1))
echo "$n" > "{curl_count_file}"
if [ "${{STUB_ALWAYS_FAIL:-0}}" = "1" ] || [ "$n" -lt 5 ]; then
  exit 7
fi
printf '{{"ok": true, "draining": false, "server_version": "1.5.0"}}\\n'
exit 0
""",
        encoding="utf-8",
    )
    fake_curl.chmod(0o755)

    env = {
        **dict(os.environ),
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "DALTON_DEPLOY_LIB_ONLY": "1",
        "DALTON_BRIDGE_POLL_INTERVAL": "0",
    }
    env.pop("DALTON_BRIDGE_WAIT_TIMEOUT", None)

    # 1. Default BRIDGE_WAIT_TIMEOUT is 300 and progress logs emit every 30s before succeeding
    res_ok = subprocess.run(
        [
            "bash",
            "-c",
            f'source "{deploy_sh}"; echo "DEFAULT_TIMEOUT=$BRIDGE_WAIT_TIMEOUT"; wait_bridge_health',
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert "DEFAULT_TIMEOUT=300" in res_ok.stdout
    assert "bridge health: still waiting (" in res_ok.stdout
    assert "/300s elapsed," in res_ok.stdout
    assert "bridge health ok" in res_ok.stdout

    # 2. Override DALTON_BRIDGE_WAIT_TIMEOUT=70 with persistent failure -> emits progress and fails with 70s
    clock_file.unlink(missing_ok=True)
    curl_count_file.unlink(missing_ok=True)
    res_fail = subprocess.run(
        [
            "bash",
            "-c",
            f'source "{deploy_sh}"; echo "CFG_TIMEOUT=$BRIDGE_WAIT_TIMEOUT"; wait_bridge_health',
        ],
        env={**env, "DALTON_BRIDGE_WAIT_TIMEOUT": "70", "STUB_ALWAYS_FAIL": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_fail.returncode == 1
    assert "CFG_TIMEOUT=70" in res_fail.stdout
    assert "bridge health: still waiting (" in res_fail.stdout
    assert "/70s elapsed," in res_fail.stdout
    assert "bridge health: failed (not ready within 70s)" in res_fail.stdout
