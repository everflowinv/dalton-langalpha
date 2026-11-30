"""Unit tests for deploy_main.sh and standalone upgrade.sh backend drain mode."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEPLOY_SCRIPT = _REPO_ROOT / "scripts/dalton/ops/prod/deploy_main.sh"


def _setup_drain_deploy_env(
    tmp_path: Path,
    *,
    drain_statuses: list[dict[str, Any]],
    drain_start_rc: int = 0,
    fail_post_drain_step: bool = False,
) -> dict[str, Path | str]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)

    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.name", "Test"], check=True)
    (seed / "src/dalton/migrations/versions").mkdir(parents=True)
    (seed / "migrations/versions").mkdir(parents=True)
    (seed / "src/dalton/migrations/versions/d066_base.py").write_text(
        "revision = 'd066'\ndown_revision = None\n"
    )
    (seed / "migrations/versions/156_base.py").write_text(
        "revision = '156'\ndown_revision = None\n"
    )
    (seed / "scripts/dalton/ops/prod").mkdir(parents=True)
    (seed / "scripts/dalton/ops/prod/backend_busy_threads.sql").write_text(
        "SELECT count(*) FROM conversation_threads WHERE current_status = 'in_progress'\n"
    )
    (seed / "web").mkdir(parents=True)
    (seed / "web/.keep").write_text("")
    (seed / "app.py").write_text("v1\n")
    (seed / "scripts/dalton/build_frontend_prod.sh").write_text(
        """#!/bin/bash
out_dir="web/dist"
while [ $# -gt 0 ]; do
  case "$1" in
    --out-dir) out_dir="$2"; shift ;;
    --out-dir=*) out_dir="${1#--out-dir=}" ;;
  esac
  shift
done
mkdir -p "${out_dir}/assets" "${out_dir}/help"
echo '<!doctype html><div id="root"></div>' > "${out_dir}/index.html"
echo '{"build":"index-test.js"}' > "${out_dir}/version.json"
echo 'console.log("ok")' > "${out_dir}/assets/index-test.js"
echo '<h1>Help</h1>' > "${out_dir}/help/index.html"
echo "frontend_build" >> "${DALTON_TEST_EVENTS_TRACE}"
echo 'OK: Production bundle'
exit 0
"""
    )
    (seed / "scripts/dalton/check_public_edge.sh").write_text("#!/bin/bash\necho 'edge ok'\nexit 0\n")
    (seed / "scripts/dalton/research_runtime").mkdir(parents=True, exist_ok=True)
    (seed / "scripts/dalton/research_runtime/.keep").write_text("")
    (seed / "scripts/dalton/researchdata_bridge.py").write_text(
        "import sys\nif '--self-test' in sys.argv:\n    print('researchdata-bridge self-test ok')\n    sys.exit(0)\n"
    )
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "v1"], check=True)
    subprocess.run(["git", "-C", str(seed), "branch", "-M", "dalton/main"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "-u", "origin", "dalton/main"], check=True)
    v1 = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "-q", "-b", "dalton/main", str(origin), str(repo)], check=True)
    (repo / ".venv/bin").mkdir(parents=True, exist_ok=True)
    (repo / ".venv/bin/python").symlink_to(_REPO_ROOT / ".venv/bin/python")
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)

    # Advance origin to v2
    (seed / "app.py").write_text("v2\n")
    subprocess.run(["git", "-C", str(seed), "commit", "-qam", "v2"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)
    v2 = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    events_trace = tmp_path / "events.trace"
    events_trace.write_text("")
    backup_log = tmp_path / "pg-backup.log"
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    backup_log.write_text(f"{now_str} ok  16G /backups/recent.dump\n")

    wait_idle = tmp_path / "wait_idle.sh"
    wait_idle.write_text(
        f'#!/bin/bash\necho "wait_backend_idle" >> "{events_trace}"\nexit 0\n'
    )
    wait_idle.chmod(0o755)

    statuses_file = tmp_path / "drain_statuses.jsonl"
    statuses_file.write_text(
        "\n".join(json.dumps(s, ensure_ascii=False) for s in drain_statuses) + "\n"
    )
    status_idx_file = tmp_path / "drain_status.idx"
    status_idx_file.write_text("0\n")

    (fake_bin / "launchctl").write_text(
        f"""#!/bin/bash
echo "launchctl:$*" >> "{events_trace}"
if [ "$1" = "kickstart" ]; then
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
fi
exit 0
"""
    )

    fail_restart_snippet = (
        'if [ "$1" = "restart" ]; then echo "docker:restart_fail" >> "'
        + str(events_trace)
        + '"; exit 1; fi'
        if fail_post_drain_step
        else 'if [ "$1" = "restart" ]; then echo "docker:restart:$2" >> "'
        + str(events_trace)
        + '"; exit 0; fi'
    )

    (fake_bin / "docker").write_text(
        f"""#!/bin/bash
{fail_restart_snippet}
if [ "$1" = "exec" ]; then
  if echo "$*" | grep -q "src.server.ops.drain"; then
    subcmd=""
    for tok in "$@"; do
      case "$tok" in
        start|status|stop) subcmd="$tok"; break ;;
      esac
    done
    echo "drain:${{subcmd}}:$*" >> "{events_trace}"
    if [ "$subcmd" = "start" ]; then
      if [ "{drain_start_rc}" != "0" ]; then
        echo "ERROR: dalton_backend_drain table does not exist" >&2
        exit {drain_start_rc}
      fi
      echo '{{"draining": true}}'
      exit 0
    elif [ "$subcmd" = "status" ]; then
      idx=$(cat "{status_idx_file}")
      line_no=$((idx + 1))
      total=$(wc -l < "{statuses_file}" | tr -d '[:space:]')
      if [ "$line_no" -gt "$total" ]; then
        line_no="$total"
      fi
      echo "$((idx + 1))" > "{status_idx_file}"
      sed -n "${{line_no}}p" "{statuses_file}"
      exit 0
    elif [ "$subcmd" = "stop" ]; then
      echo '{{"draining": false}}'
      exit 0
    fi
  fi
  if echo "$*" | grep -q "conversation_threads"; then
    echo "psql_busy_check" >> "{events_trace}"
    echo "0"
    exit 0
  fi
fi
exit 0
"""
    )
    (fake_bin / "curl").write_text("#!/bin/bash\necho 200\nexit 0\n")
    (fake_bin / "uv").write_text("#!/bin/bash\nexit 0\n")
    (fake_bin / "pnpm").write_text("#!/bin/bash\nexit 0\n")
    for name in ("launchctl", "docker", "curl", "uv", "pnpm"):
        (fake_bin / name).chmod(0o755)
    (fake_bin / "python3").symlink_to(_REPO_ROOT / ".venv/bin/python")

    return {
        "origin": origin,
        "seed": seed,
        "repo": repo,
        "v1": v1,
        "v2": v2,
        "fake_bin": fake_bin,
        "backup_log": backup_log,
        "wait_idle": wait_idle,
        "events_trace": events_trace,
    }


def _run_deploy(
    ctx: dict[str, Path | str],
    tmp_path: Path,
    *,
    args: str = "",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    script = f"""
set -uo pipefail
DALTON_DEPLOY_LIB_ONLY=1
source "{_DEPLOY_SCRIPT}"
WAIT_IDLE_SCRIPT="{ctx['wait_idle']}"
get_dalton_alembic_version() {{ printf 'd066'; }}
get_upstream_alembic_version() {{ printf '156'; }}
run_deploy_main {args}
"""
    env = {
        "PATH": f"{ctx['fake_bin']}:/bin:/usr/bin",
        "HOME": str(tmp_path),
        "DALTON_REPO_ROOT": str(ctx["repo"]),
        "DALTON_PG_BACKUP_LOG": str(ctx["backup_log"]),
        "DALTON_DEPLOY_BACKUP_POLL_S": "0",
        "DALTON_ALEMBIC_QUERY_RETRY_DELAY_S": "0",
        "DALTON_DRAIN_DEADLINE_MIN": "15",
        "DALTON_DRAIN_POLL_S": "0",
        "DALTON_TEST_EVENTS_TRACE": str(ctx["events_trace"]),
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_deploy_drain_mode_proceeds_immediately_when_idle_after_backup_and_build(
    tmp_path: Path,
) -> None:
    ctx = _setup_drain_deploy_env(
        tmp_path,
        drain_statuses=[
            {
                "draining": True,
                "expired": False,
                "remaining_seconds": 890,
                "in_progress_conversations": 0,
                "in_progress_subagents": 0,
                "pending_automations": 4,
                "running_automations": 0,
                "idle": True,
                "in_progress_items": [],
            }
        ],
    )

    res = _run_deploy(ctx, tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr

    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert "wait_backend_idle" not in events
    idx_backup = next(i for i, e in enumerate(events) if e.startswith("launchctl:kickstart"))
    idx_fe = events.index("frontend_build")
    idx_drain_start = next(i for i, e in enumerate(events) if e.startswith("drain:start:"))
    idx_drain_status = next(i for i, e in enumerate(events) if e.startswith("drain:status:"))
    idx_restart = next(i for i, e in enumerate(events) if e.startswith("docker:restart:"))
    idx_drain_stop = next(i for i, e in enumerate(events) if e.startswith("drain:stop:"))

    # Backup and frontend build finish BEFORE drain start; restart happens after idle status; stop after restart
    assert idx_backup < idx_fe < idx_drain_start < idx_drain_status < idx_restart < idx_drain_stop
    assert "backend drain idle (conversations=0, subagents=0, running_automations=0, pending_automations=4)" in res.stdout
    assert "backend drain stopped" in res.stdout


def test_deploy_drain_mode_proceeds_at_deadline_and_lists_interrupted_work(
    tmp_path: Path,
) -> None:
    ctx = _setup_drain_deploy_env(
        tmp_path,
        drain_statuses=[
            {
                "draining": True,
                "expired": False,
                "remaining_seconds": 30,
                "in_progress_conversations": 1,
                "in_progress_subagents": 1,
                "pending_automations": 2,
                "running_automations": 1,
                "idle": False,
                "in_progress_items": [],
            },
            {
                "draining": False,
                "expired": True,
                "remaining_seconds": 0,
                "in_progress_conversations": 1,
                "in_progress_subagents": 1,
                "pending_automations": 3,
                "running_automations": 1,
                "idle": False,
                "in_progress_items": [
                    {
                        "kind": "conversation",
                        "user": "Alice",
                        "title": "TSMC Earnings Model",
                        "started_at": "2026-11-30T13:45:00+00:00",
                    },
                    {
                        "kind": "subagent",
                        "user": "Alice",
                        "title": "Fetch capex guidance",
                        "started_at": "2026-11-30T13:48:00+00:00",
                    },
                    {
                        "kind": "automation",
                        "user": "system:dalton-company",
                        "title": "Morning Semi Digest",
                        "started_at": "2026-11-30T13:50:00+00:00",
                    },
                ],
            },
        ],
    )

    res = _run_deploy(ctx, tmp_path, extra_env={"DALTON_DRAIN_DEADLINE_MIN": "5"})
    assert res.returncode == 0, res.stdout + res.stderr

    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert any("--deadline-minutes 5" in e for e in events if e.startswith("drain:start:"))
    assert sum(1 for e in events if e.startswith("drain:status:")) == 2
    assert any(e.startswith("docker:restart:") for e in events)
    assert any(e.startswith("drain:stop:") for e in events)

    assert "backend drain deadline reached (5m) with in-progress work remaining" in res.stdout
    assert "interrupted [conversation] user=Alice title=TSMC Earnings Model started_at=2026-11-30T13:45:00+00:00" in res.stdout
    assert "interrupted [subagent] user=Alice title=Fetch capex guidance started_at=2026-11-30T13:48:00+00:00" in res.stdout
    assert "interrupted [automation] user=system:dalton-company title=Morning Semi Digest started_at=2026-11-30T13:50:00+00:00" in res.stdout


def test_deploy_wait_full_idle_flag_uses_legacy_wait_script_and_skips_drain(
    tmp_path: Path,
) -> None:
    ctx = _setup_drain_deploy_env(tmp_path, drain_statuses=[])
    res = _run_deploy(ctx, tmp_path, args="--wait-full-idle")
    assert res.returncode == 0, res.stdout + res.stderr

    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert "wait_backend_idle" in events
    assert "psql_busy_check" in events
    assert not any(e.startswith("drain:") for e in events)


def test_deploy_revert_clears_backend_drain_if_restart_fails(tmp_path: Path) -> None:
    ctx = _setup_drain_deploy_env(
        tmp_path,
        drain_statuses=[
            {
                "draining": True,
                "expired": False,
                "remaining_seconds": 800,
                "in_progress_conversations": 0,
                "in_progress_subagents": 0,
                "pending_automations": 0,
                "running_automations": 0,
                "idle": True,
                "in_progress_items": [],
            }
        ],
        fail_post_drain_step=True,
    )
    res = _run_deploy(ctx, tmp_path)
    assert res.returncode != 0
    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert any(e.startswith("drain:start:") for e in events)
    assert any(e.startswith("drain:stop:") for e in events)


def test_deploy_drain_first_rollout_table_missing_degrades_gracefully(tmp_path: Path) -> None:
    ctx = _setup_drain_deploy_env(
        tmp_path,
        drain_start_rc=3,
        drain_statuses=[
            {
                "draining": False,
                "expired": False,
                "table_ready": False,
                "remaining_seconds": None,
                "in_progress_conversations": 0,
                "in_progress_subagents": 0,
                "pending_automations": 0,
                "running_automations": 0,
                "idle": True,
                "in_progress_items": [],
            }
        ],
    )
    res = _run_deploy(ctx, tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "not ready yet (first rollout)" in res.stderr
    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert any(e.startswith("docker:restart:") for e in events)


def test_standalone_upgrade_drain_helpers_idle_and_deadline(tmp_path: Path) -> None:
    upgrade_script = _REPO_ROOT / "scripts/standalone/upgrade.sh"
    src = upgrade_script.read_text(encoding="utf-8")
    start_marker = "BACKEND_DRAIN_STARTED=0\n"
    end_marker = "\ndrain_backend_before_stop\n"
    idx_s = src.index(start_marker)
    idx_e = src.index(end_marker)
    helper_block = src[idx_s:idx_e]

    statuses_file = tmp_path / "up_statuses.jsonl"
    statuses_file.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "draining": True,
                        "expired": False,
                        "remaining_seconds": 60,
                        "in_progress_conversations": 1,
                        "in_progress_subagents": 0,
                        "pending_automations": 1,
                        "running_automations": 0,
                        "idle": False,
                        "in_progress_items": [],
                    }
                ),
                json.dumps(
                    {
                        "draining": False,
                        "expired": True,
                        "remaining_seconds": 0,
                        "in_progress_conversations": 1,
                        "in_progress_subagents": 0,
                        "pending_automations": 1,
                        "running_automations": 0,
                        "idle": False,
                        "in_progress_items": [
                            {
                                "kind": "conversation",
                                "user": "Bob",
                                "title": "Standalone Macro Review",
                                "started_at": "2026-11-30T14:00:00+00:00",
                            }
                        ],
                    }
                ),
            ]
        )
        + "\n"
    )
    idx_file = tmp_path / "up_idx.txt"
    idx_file.write_text("0\n")
    trace_file = tmp_path / "up_trace.txt"
    trace_file.write_text("")

    runner = f"""
set -euo pipefail
info() {{ echo "INFO: $*"; }}
ok() {{ echo "OK: $*"; }}
warn() {{ echo "WARN: $*"; }}
compose_cmd() {{
  if [[ "$1" == "ps" ]]; then
    echo "backend"
    return 0
  fi
  if [[ "$1" == "exec" ]]; then
    local subcmd=""
    for tok in "$@"; do
      case "$tok" in
        start|status|stop) subcmd="$tok"; break ;;
      esac
    done
    echo "upgrade_drain:${{subcmd}}" >> "{trace_file}"
    if [[ "$subcmd" == "start" ]]; then
      echo '{{"draining": true}}'
      return 0
    elif [[ "$subcmd" == "status" ]]; then
      local idx line_no total
      idx=$(cat "{idx_file}")
      line_no=$((idx + 1))
      total=$(wc -l < "{statuses_file}" | tr -d '[:space:]')
      if [[ "$line_no" -gt "$total" ]]; then line_no="$total"; fi
      echo "$((idx + 1))" > "{idx_file}"
      sed -n "${{line_no}}p" "{statuses_file}"
      return 0
    elif [[ "$subcmd" == "stop" ]]; then
      echo '{{"draining": false}}'
      return 0
    fi
  fi
  return 0
}}
DALTON_DRAIN_DEADLINE_MIN=3
DALTON_DRAIN_POLL_S=0
{helper_block}
drain_backend_before_stop
stop_backend_drain_if_started
"""
    res = subprocess.run(["bash", "-c", runner], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "Backend drain deadline reached (3m)" in res.stdout
    assert "interrupted [conversation] user=Bob title=Standalone Macro Review started_at=2026-11-30T14:00:00+00:00" in res.stdout
    assert "Backend drain mode cleared." in res.stdout
    assert trace_file.read_text().splitlines() == [
        "upgrade_drain:start",
        "upgrade_drain:status",
        "upgrade_drain:status",
        "upgrade_drain:stop",
    ]
