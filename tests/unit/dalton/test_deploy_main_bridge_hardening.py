"""Unit tests for deploy_main.sh research-host & researchdata-bridge hardening:
- pre-deploy offline --self-test for bridge (always) and research-host (with --bridge when loaded)
- reading interpreter, PYTHONPATH, and WorkingDirectory from LaunchAgent plists (with defaults)
- secret redaction & last-20-lines truncation on self-test failure
- strict host .venv sync failure handling (revert without restarting backend)
- --bridge restart ordering: research-host drain/kickstart/healthz -> bridge kickstart/healthz -> backend health
- research-host drain timeout revert & recovery
- skipping research-host when unloaded in launchd
- revert path restart ordering, failed_steps, manual instructions, and research_host_touched in 部署记录
- --self-test CLI flags offline behavior (using create_autospec)
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import create_autospec

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEPLOY_SCRIPT = _REPO_ROOT / "scripts/dalton/ops/prod/deploy_main.sh"

_TEST_ADMIN_TOKEN = "rh-admin-secret-9f8e7d6c5b4a3210"
_TEST_HOST_TOKEN = "rh-mcp-secret-1122334455667788"
_TEST_BRIDGE_TOKEN = "br-mcp-secret-aabbccddeeff9900"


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
    bridge_self_test_fail: bool = False,
    bridge_self_test_lines: int = 30,
    research_host_self_test_fail: bool = False,
    drain_polls_before_zero: int = 1,
    drain_timeout: bool = False,
    backend_health_fail: bool = False,
    revert_host_kickstart_fail: bool = False,
    revert_bridge_health_fail: bool = False,
    with_migration_change: bool = False,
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
        ":8088 {\n  handle /__edge_health {\n    respond \"dalton-edge-ok releases-v1\" 200\n  }\n}\n"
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
    (seed / "scripts/dalton/ops/prod/wait_backend_idle.sh").write_text("#!/bin/bash\nexit 0\n")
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
    fh.write(f"bridge:argv={{sys.argv[1:]}}:cwd={{os.getcwd()}}:py={{sys.executable}}:pp={{os.environ.get('PYTHONPATH', '')}}\\n")
with open({str(events_trace)!r}, "a", encoding="utf-8") as fh:
    fh.write("self_test:bridge\\n")
if "--self-test" in sys.argv:
    print("researchdata-bridge self-test ok (v1)")
    sys.exit(0)
"""
    host_v1 = f"""import os, sys
with open({str(self_test_trace)!r}, "a", encoding="utf-8") as fh:
    fh.write(f"research_host:argv={{sys.argv[1:]}}:cwd={{os.getcwd()}}:py={{sys.executable}}:pp={{os.environ.get('PYTHONPATH', '')}}\\n")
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

    # Env files with test tokens
    cfg_dir = tmp_path / ".config/dalton"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    host_env_file = cfg_dir / "research-host.env"
    host_env_file.write_text(
        f'DALTON_RESEARCH_ADMIN_TOKEN="{_TEST_ADMIN_TOKEN}"\n'
        f'DALTON_RESEARCH_HOST_TOKEN="{_TEST_HOST_TOKEN}"\n'
    )
    bridge_env_file = cfg_dir / "researchdata-bridge.env"
    bridge_env_file.write_text(f'DALTON_BRIDGE_TOKEN="{_TEST_BRIDGE_TOKEN}"\n')
    (repo / ".env").write_text("DALTON_HOST_PLATFORM=macos\n")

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
                    str(host_env_file),
                    "--repo-env-file",
                    str(repo / ".env"),
                ],
                "WorkingDirectory": str(repo),
                "EnvironmentVariables": {
                    "PYTHONPATH": f"{repo}/src:{repo}",
                    "DALTON_RESEARCH_HOST_ENV_FILE": str(host_env_file),
                },
            },
        )

    # Push v2
    (seed / "app.py").write_text("v2\n")
    if bridge_self_test_fail:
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
        (seed / "src/dalton/research_host/__main__.py").write_text(
            f"import os, sys\n"
            f"with open({str(events_trace)!r}, 'a', encoding='utf-8') as fh:\n"
            f"    fh.write('self_test:research_host\\n')\n"
            f"print('DALTON_RESEARCH_ADMIN_TOKEN={_TEST_ADMIN_TOKEN}')\n"
            f"print('Authorization: Bearer {_TEST_HOST_TOKEN}', file=sys.stderr)\n"
            f"print('bare secret {_TEST_ADMIN_TOKEN}', file=sys.stderr)\n"
            f"print('ImportError: broken research_host dependency', file=sys.stderr)\n"
            f"sys.exit(1)\n"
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
  next=$((cur + 10))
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

    # Track forward vs revert phase via kickstart count
    host_ks_count = tmp_path / "host_ks.count"
    host_ks_count.write_text("0")
    bridge_ks_count = tmp_path / "bridge_ks.count"
    bridge_ks_count.write_text("0")
    backend_health_count = tmp_path / "backend_health.count"
    backend_health_count.write_text("0")
    drain_poll_count = tmp_path / "drain_poll.count"
    drain_poll_count.write_text("0")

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
    if [[ "$*" == *"com.dalton.research-host"* ]]; then
      if [ "{1 if research_host_loaded else 0}" = "1" ]; then
        echo "state = running"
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
      if [ "$c" -ge 2 ] && [ "{1 if revert_host_kickstart_fail else 0}" = "1" ]; then
        exit 1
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
      echo "124 0 com.dalton.research-host"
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
    if [[ "$*" == *"alembic_version_dalton"* ]]; then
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
    if [ "${{2:-}}" = "config" ] && [ "${{3:-}}" = "--services" ]; then
      echo "backend"
      echo "crawler"
      exit 0
    elif [ "${{2:-}}" = "config" ] || [[ "$*" == *" config"* ]]; then
      echo "services:"
      echo "  edge:"
      echo "    volumes:"
      echo "      - ./web/releases:/srv-releases:ro"
      exit 0
    elif [ "${{2:-}}" = "up" ]; then
      echo "docker:compose_up:$*" >> "{events_trace}"
      exit 0
    fi
    ;;
esac
echo "UNEXPECTED_DOCKER:$*" >&2
exit 99
"""
    )

    (fake_bin / "curl").write_text(
        f"""#!/bin/bash
set -euo pipefail
echo "$*" >> "{curl_argv_trace}"
if [[ "$*" == *":8951/admin/drain"* ]]; then
  hdr="$(cat)"
  if [ "$hdr" != "Authorization: Bearer {_TEST_ADMIN_TOKEN}" ]; then
    echo "curl:research_host_drain:bad_token" >> "{events_trace}"
    exit 22
  fi
  if [[ "$*" == *"-X POST"* ]]; then
    echo "curl:research_host_drain_post" >> "{events_trace}"
    if [ "{1 if drain_timeout else 0}" = "1" ] || [ "{drain_polls_before_zero}" -gt 0 ]; then
      echo '{{"ok":true,"draining":true,"in_flight":2}}'
    else
      echo '{{"ok":true,"draining":true,"in_flight":0}}'
    fi
    exit 0
  else
    p=$(( $(cat "{drain_poll_count}") + 1 ))
    echo "$p" > "{drain_poll_count}"
    echo "curl:research_host_drain_get:#${{p}}" >> "{events_trace}"
    if [ "{1 if drain_timeout else 0}" = "1" ]; then
      echo '{{"ok":true,"draining":true,"in_flight":2}}'
    elif [ "$p" -ge "{drain_polls_before_zero}" ]; then
      echo '{{"ok":true,"draining":true,"in_flight":0}}'
    else
      echo '{{"ok":true,"draining":true,"in_flight":1}}'
    fi
    exit 0
  fi
fi
if [[ "$*" == *":8951/healthz"* ]]; then
  echo "curl:research_host_healthz" >> "{events_trace}"
  echo '{{"ok":true,"draining":false,"in_flight":0}}'
  exit 0
fi
if [[ "$*" == *":8960/healthz"* ]]; then
  bc=$(cat "{bridge_ks_count}")
  echo "curl:bridge_healthz:#${{bc}}" >> "{events_trace}"
  if [ "$bc" -ge 2 ] && [ "{1 if revert_bridge_health_fail else 0}" = "1" ]; then
    echo '{{"ok":false,"draining":false}}'
    exit 0
  fi
  echo '{{"ok":true,"draining":false}}'
  exit 0
fi
if [[ "$*" == *":8000/health"* ]]; then
  bhc=$(( $(cat "{backend_health_count}") + 1 ))
  echo "$bhc" > "{backend_health_count}"
  echo "curl:backend_health:#${{bhc}}" >> "{events_trace}"
  # Fail during forward check when backend_health_fail=1 (first 81 calls = wait_backend_health loop + status probe),
  # then succeed on post-revert health check.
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
if [ "{1 if uv_sync_fail else 0}" = "1" ]; then
  if [ "$(git -C "{repo}" rev-parse HEAD)" = "{v2}" ]; then
    echo "error: Failed to sync .venv" >&2
    exit 1
  fi
fi
exit 0
"""
    )
    (fake_bin / "pnpm").write_text("#!/bin/bash\nexit 0\n")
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
        "lock_file": tmp_path / "locks/deploy_main.lock",
        "events_trace": events_trace,
        "uv_trace": uv_trace,
        "curl_argv_trace": curl_argv_trace,
        "self_test_trace": self_test_trace,
        "launch_agents_dir": launch_agents_dir,
        "host_env_file": host_env_file,
    }


def _run_deploy(
    ctx: dict[str, Path | str],
    tmp_path: Path,
    *,
    args: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    repo = Path(ctx["repo"])
    env = {
        "PATH": f"{ctx['fake_bin']}:/bin:/usr/bin",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "DALTON_REPO_ROOT": str(repo),
        "DALTON_PG_BACKUP_LOG": str(ctx["backup_log"]),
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
    if extra_env:
        env.update(extra_env)
    cmd = ["bash", str(repo / "scripts/dalton/ops/prod/deploy_main.sh"), *(args or [])]
    return subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)


def _assert_no_test_tokens(res: subprocess.CompletedProcess[str]) -> None:
    combined = res.stdout + "\n" + res.stderr
    for secret in (_TEST_ADMIN_TOKEN, _TEST_HOST_TOKEN, _TEST_BRIDGE_TOKEN):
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
    # Lines 1..12 were truncated out by last-20-lines cap
    assert "bridge-diag-line-1 " not in res.stderr
    assert "bridge-diag-line-30 " in res.stderr
    # Code reverted to v1 and backend was never restarted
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
    1) self-tests run using plist interpreter, PYTHONPATH, and WorkingDirectory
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
    # Token must never appear in curl argv
    curl_argv = Path(ctx["curl_argv_trace"]).read_text()
    assert _TEST_ADMIN_TOKEN not in curl_argv
    assert _TEST_HOST_TOKEN not in curl_argv
    assert _TEST_BRIDGE_TOKEN not in curl_argv

    # Verify plist interpreter, PYTHONPATH, and WorkingDirectory were honored
    st_lines = Path(ctx["self_test_trace"]).read_text().splitlines()
    repo = Path(ctx["repo"])
    bridge_st = [line for line in st_lines if line.startswith("bridge:")][0]
    host_st = [line for line in st_lines if line.startswith("research_host:")][0]
    assert "--self-test" in bridge_st
    assert f"pp={repo}/src:{repo}" in bridge_st
    assert str((repo / "scripts/dalton/research_runtime").resolve()) in bridge_st
    assert "--self-test" in host_st
    assert f"pp={repo}/src:{repo}" in host_st
    assert str(repo.resolve()) in host_st

    # Verify strict order: self-tests -> research-host drain -> host kickstart -> host healthz
    # -> bridge kickstart -> bridge healthz -> backend restart -> backend health
    events = Path(ctx["events_trace"]).read_text().splitlines()
    idx_bridge_st = events.index("self_test:bridge")
    idx_host_st = events.index("self_test:research_host")
    idx_drain_post = events.index("curl:research_host_drain_post")
    idx_drain_get = events.index("curl:research_host_drain_get:#1")
    idx_host_ks = events.index("launchctl:kickstart:research-host:#1")
    idx_host_hz = events.index("curl:research_host_healthz")
    idx_bridge_ks = events.index("launchctl:kickstart:bridge:#1")
    idx_bridge_hz = events.index("curl:bridge_healthz:#1")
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


def test_research_host_drain_timeout_reverts_and_restarts_research_host(tmp_path: Path) -> None:
    """When :8951/admin/drain never reaches in_flight == 0 before timeout, deploy stops,
    reverts code, restarts research-host so it exits draining state, and does not touch bridge/backend."""
    ctx = _setup_bridge_deploy_env(
        tmp_path,
        research_host_loaded=True,
        drain_timeout=True,
    )
    res = _run_deploy(ctx, tmp_path, args=["--bridge"])
    assert res.returncode != 0
    _assert_no_test_tokens(res)
    assert "research-host drain timed out" in res.stderr
    assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v1"]

    events = Path(ctx["events_trace"]).read_text().splitlines()
    idx_drain_post = events.index("curl:research_host_drain_post")
    idx_reset = events.index("git:reset")
    idx_host_revert_ks = events.index("launchctl:kickstart:research-host:#1")
    idx_host_revert_hz = events.index("curl:research_host_healthz")
    assert idx_drain_post < idx_reset < idx_host_revert_ks < idx_host_revert_hz
    assert not any("kickstart:bridge" in e for e in events)
    assert not any(e.startswith("docker:restart") for e in events)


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
    idx_bridge_hz = events.index("curl:bridge_healthz:#1")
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
    idx_rev_bridge_hz = post_reset.index("curl:bridge_healthz:#2")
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


def test_research_host_and_bridge_self_test_cli_offline_no_writes(tmp_path: Path, monkeypatch) -> None:
    """Verify --self-test flags on both real entrypoints parse config offline without starting
    servers, binding sockets, or writing data (using create_autospec)."""
    import src.dalton.research_host.__main__ as rh_main

    host_env = tmp_path / "research-host.env"
    host_env.write_text(
        f"DALTON_RESEARCH_HOST_TOKEN={_TEST_HOST_TOKEN}\n"
        f"DALTON_RESEARCH_ADMIN_TOKEN={_TEST_ADMIN_TOKEN}\n"
        f"DALTON_RESEARCH_HOME={tmp_path / 'nonexistent-data-dir'}\n",
        encoding="utf-8",
    )
    repo_env = tmp_path / "repo.env"
    repo_env.write_text("DALTON_PROFILE=everflow\n", encoding="utf-8")

    mock_create_app = create_autospec(rh_main.create_app, spec_set=True)
    mock_uvicorn_run = create_autospec(rh_main.uvicorn.run, spec_set=True)
    monkeypatch.setattr(rh_main, "create_app", mock_create_app)
    monkeypatch.setattr(rh_main.uvicorn, "run", mock_uvicorn_run)

    rc = rh_main.main(
        [
            "--env-file",
            str(host_env),
            "--repo-env-file",
            str(repo_env),
            "--self-test",
        ]
    )
    assert rc == 0
    mock_create_app.assert_not_called()
    mock_uvicorn_run.assert_not_called()
    assert not (tmp_path / "nonexistent-data-dir").exists()

    # Subprocess smoke test of real researchdata_bridge.py --self-test with isolated HOME
    iso_home = tmp_path / "iso_home"
    iso_home.mkdir()
    bridge_env = iso_home / "bridge.env"
    bridge_env.write_text(f"DALTON_BRIDGE_TOKEN={_TEST_BRIDGE_TOKEN}\n", encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            str(_REPO_ROOT / "scripts/dalton/researchdata_bridge.py"),
            "--self-test",
        ],
        cwd=str(_REPO_ROOT / "scripts/dalton/research_runtime"),
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(iso_home),
            "PYTHONPATH": f"{_REPO_ROOT / 'src'}:{_REPO_ROOT}",
            "DALTON_BRIDGE_ENV_FILE": str(bridge_env),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "researchdata-bridge self-test ok" in proc.stdout
    assert _TEST_BRIDGE_TOKEN not in (proc.stdout + proc.stderr)
    # No data files written under isolated HOME besides bridge.env
    assert sorted(p.name for p in iso_home.iterdir()) == ["bridge.env"]
