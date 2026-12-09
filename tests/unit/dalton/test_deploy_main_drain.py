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
    drain_statuses: list[dict[str, Any] | str],
    drain_start_rc: int = 0,
    pg_drain_active_on_check: bool = False,
    fail_post_drain_step: bool = False,
    pg_stop_fail_attempts: int = 0,
    backend_stop_fails: bool = False,
    fallback_psql_responses: list[str] | None = None,
    bridge_mode: bool = False,
    backend_running_probe: str = "true",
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
    if bridge_mode:
        (seed / "src/dalton/research_host").mkdir(parents=True, exist_ok=True)
        (seed / "src/dalton/research_host/__init__.py").write_text("")
        (seed / "src/dalton/research_host/__main__.py").write_text(
            "import sys\nif '--self-test' in sys.argv:\n    print('research-host self-test ok')\n    sys.exit(0)\n"
        )
        rh_env_dir = tmp_path / ".config/dalton"
        rh_env_dir.mkdir(parents=True, exist_ok=True)
        (rh_env_dir / "research-host.env").write_text("DALTON_RESEARCH_ADMIN_TOKEN=test-token\n")
        (rh_env_dir / "researchdata-bridge.env").write_text("DALTON_BRIDGE_ADMIN_TOKEN=test-bridge-token\n")
        (tmp_path / "rh.pid").write_text("501\n")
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
    basebackup_log = tmp_path / "pg-basebackup.log"
    basebackup_dir = tmp_path / "pg-base"
    incr_script = tmp_path / "pg_incremental_backup.sh"
    full_id = "full-20261202-drain-root"
    full_bdir = basebackup_dir / full_id
    incr_id = "incr-20261202-drain-deploy"
    incr_bdir = basebackup_dir / incr_id
    incr_meta_dir = basebackup_dir / "meta"
    incr_script.write_text(
        f"""#!/bin/bash
set -euo pipefail
echo "pg_incremental_backup:$*" >> "{events_trace}"
mkdir -p "{full_bdir}" "{incr_bdir}" "{incr_meta_dir}"
printf '{{"PostgreSQL-Backup-Manifest-Version":2,"backup_id":"{full_id}"}}\\n' > "{full_bdir}/backup_manifest"
_fsha="$(shasum -a 256 "{full_bdir}/backup_manifest" | awk '{{print $1}}')"
printf '{{"backup_id":"{full_id}","kind":"full","tag":"weekly","chain_full_id":"{full_id}","parent_id":null,"verified":true,"manifest_sha256":"%s"}}\\n' "$_fsha" > "{incr_meta_dir}/{full_id}.json"
printf '{{"PostgreSQL-Backup-Manifest-Version":2,"backup_id":"{incr_id}"}}\\n' > "{incr_bdir}/backup_manifest"
_msha="$(shasum -a 256 "{incr_bdir}/backup_manifest" | awk '{{print $1}}')"
printf '{{"backup_id":"{incr_id}","kind":"incremental","tag":"deploy","chain_full_id":"{full_id}","parent_id":"{full_id}","verified":true,"manifest_sha256":"%s"}}\\n' "$_msha" > "{incr_meta_dir}/{incr_id}.json"
echo "$(date '+%F %T') ok  32.0M {incr_bdir} id={incr_id} kind=incremental tag=deploy verified=true"
""",
        encoding="utf-8",
    )
    incr_script.chmod(0o755)

    wait_idle = tmp_path / "wait_idle.sh"
    wait_idle.write_text(
        f'#!/bin/bash\necho "wait_backend_idle" >> "{events_trace}"\nexit 0\n'
    )
    wait_idle.chmod(0o755)

    statuses_file = tmp_path / "drain_statuses.jsonl"
    status_lines = [
        s if isinstance(s, str) else json.dumps(s, ensure_ascii=False)
        for s in drain_statuses
    ]
    statuses_file.write_text("\n".join(status_lines) + "\n")
    status_idx_file = tmp_path / "drain_status.idx"
    status_idx_file.write_text("0\n")

    pg_stop_attempts_file = tmp_path / "pg_stop.count"
    pg_stop_attempts_file.write_text("0\n")

    fallback_dir = tmp_path / "fallback_responses"
    fallback_dir.mkdir()
    for idx_fb, resp_body in enumerate(fallback_psql_responses or ["COUNTS|0|0|0|0|0"], start=1):
        (fallback_dir / f"resp_{idx_fb}.txt").write_text(resp_body + "\n")
    fallback_idx_file = tmp_path / "fallback_psql.idx"
    fallback_idx_file.write_text("0\n")
    fallback_total = len(fallback_psql_responses or ["COUNTS|0|0|0|0|0"])

    (fake_bin / "launchctl").write_text(
        f"""#!/bin/bash
echo "launchctl:$*" >> "{events_trace}"
if [ "$1" = "print" ] && echo "$*" | grep -q "com.dalton.host-task-daemon"; then
  exit 113
fi
if [ "$1" = "list" ]; then
  if [ "{1 if bridge_mode else 0}" = "1" ]; then
    echo "123 0 com.dalton.researchdata-bridge"
    echo "$(cat "{tmp_path}/rh.pid" 2>/dev/null || echo 501) 0 com.dalton.research-host"
  fi
  exit 0
fi
if [ "$1" = "kickstart" ] && echo "$*" | grep -q "com.dalton.research-host"; then
  echo "$(( $(cat "{tmp_path}/rh.pid" 2>/dev/null || echo 501) + 1 ))" > "{tmp_path}/rh.pid"
  exit 0
fi
if [ "$1" = "kickstart" ] && echo "$*" | grep -q "com.dalton.alphaengine-mcp"; then
  exit 0
fi
if [ "$1" = "kickstart" ] && echo "$*" | grep -q "com.dalton.researchdata-bridge"; then
  exit 0
fi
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
if [ "$1" = "inspect" ]; then
  if echo "$*" | grep -q "State.Running"; then
    echo "docker:inspect_running:$*" >> "{events_trace}"
    if [ "{backend_running_probe}" = "true" ]; then
      echo "true"
      exit 0
    elif [ "{backend_running_probe}" = "false" ]; then
      echo "false"
      exit 0
    elif [ "{backend_running_probe}" = "missing" ]; then
      echo "Error: No such object: dalton-langalpha-backend-1" >&2
      exit 1
    else
      echo "Cannot connect to the Docker daemon" >&2
      exit 124
    fi
  fi
  exit 0
fi
if [ "$1" = "exec" ]; then
  if echo "$*" | grep -q "src.server.ops.drain"; then
    subcmd=""
    for tok in "$@"; do
      case "$tok" in
        start|status|stop|mark-restarting) subcmd="$tok"; break ;;
      esac
    done
    echo "drain:${{subcmd}}:$*" >> "{events_trace}"
    if [ "$subcmd" = "start" ]; then
      if [ "{drain_start_rc}" != "0" ]; then
        echo "ERROR: drain start simulated rc={drain_start_rc}" >&2
        exit {drain_start_rc}
      fi
      echo '{{"draining": true}}'
      exit 0
    elif [ "$subcmd" = "mark-restarting" ]; then
      echo '{{"phase": "restarting"}}'
      exit 0
    elif [ "$subcmd" = "status" ]; then
      idx=$(cat "{status_idx_file}")
      line_no=$((idx + 1))
      total=$(wc -l < "{statuses_file}" | tr -d '[:space:]')
      if [ "$line_no" -gt "$total" ]; then
        line_no="$total"
      fi
      echo "$((idx + 1))" > "{status_idx_file}"
      line="$(sed -n "${{line_no}}p" "{statuses_file}")"
      if [ "$line" = "__EXIT_124__" ]; then
        exit 124
      fi
      printf '%s\\n' "$line"
      exit 0
    elif [ "$subcmd" = "stop" ]; then
      if [ "{1 if backend_stop_fails else 0}" = "1" ]; then
        echo "ERROR: backend container down" >&2
        exit 1
      fi
      echo '{{"draining": false}}'
      exit 0
    fi
  fi
  if echo "$*" | grep -q "DALTON_DRAIN_ACTIVE"; then
    echo "pg:check_active:$*" >> "{events_trace}"
    if [ "{1 if pg_drain_active_on_check else 0}" = "1" ]; then
      echo "DALTON_DRAIN_ACTIVE"
      exit 0
    fi
    exit 0
  fi
  if echo "$*" | grep -q "DALTON_DRAIN_STOPPED"; then
    att=$(( $(cat "{pg_stop_attempts_file}") + 1 ))
    echo "$att" > "{pg_stop_attempts_file}"
    echo "pg:drain_stop:#${{att}}:$*" >> "{events_trace}"
    if [ "$att" -le "{pg_stop_fail_attempts}" ]; then
      echo "ERROR: transient postgres error" >&2
      exit 1
    fi
    echo "DALTON_DRAIN_STOPPED"
    exit 0
  fi
  if echo "$*" | grep -q "DALTON_DRAIN_RESTARTING"; then
    echo "pg:mark_restarting:$*" >> "{events_trace}"
    echo "DALTON_DRAIN_RESTARTING"
    exit 0
  fi
  if echo "$*" | grep -q "conversation_threads"; then
    if echo "$*" | grep -q "statement_timeout"; then
      idx=$(cat "{fallback_idx_file}")
      line_no=$((idx + 1))
      if [ "$line_no" -gt "{fallback_total}" ]; then
        line_no="{fallback_total}"
      fi
      echo "$((idx + 1))" > "{fallback_idx_file}"
      echo "pg:fallback_idle:#${{line_no}}" >> "{events_trace}"
      cat "{fallback_dir}/resp_${{line_no}}.txt"
      exit 0
    fi
    echo "psql_busy_check" >> "{events_trace}"
    echo "0"
    exit 0
  fi
fi
exit 0
"""
    )
    (fake_bin / "curl").write_text(
        f"""#!/bin/bash
if echo "$*" | grep -q ":8951/admin/drain"; then
  echo "curl:research_host_drain" >> "{events_trace}"
  if echo "$*" | grep -q -- "-w"; then
    printf '{{"ok":true,"draining":true,"in_flight":0}}\\n200\\n'
  else
    echo '{{"ok":true,"draining":true,"in_flight":0}}'
  fi
  exit 0
fi
if echo "$*" | grep -q ":8951/admin/health"; then
  hdr="$(cat)"
  if [ "$hdr" != "Authorization: Bearer test-token" ]; then
    exit 22
  fi
  echo "curl:research_host_health" >> "{events_trace}"
  echo '{{"ok":true,"draining":false,"guidepoint_owner":"none"}}'
  exit 0
fi
if echo "$*" | grep -q ":8951/healthz"; then
  echo "curl:research_host_health" >> "{events_trace}"
  echo '{{"ok":true,"draining":false}}'
  exit 0
fi
if echo "$*" | grep -q ":8950/mcp"; then
  echo "curl:alphaengine_mcp_health" >> "{events_trace}"
  echo '{{"jsonrpc":"2.0","id":1,"result":{{"tools":[{{"name":"search"}}]}} }}'
  exit 0
fi
if echo "$*" | grep -q ":8960/admin/drain"; then
  echo "curl:bridge_drain" >> "{events_trace}"
  if echo "$*" | grep -q -- "-w"; then
    printf '{{"ok":true,"draining":true,"inflight":0,"queued":0,"ingest_inflight":0}}\\n200\\n'
  else
    echo '{{"ok":true,"draining":true,"inflight":0,"queued":0,"ingest_inflight":0}}'
  fi
  exit 0
fi
if echo "$*" | grep -q ":8960/healthz"; then
  echo "curl:bridge_health" >> "{events_trace}"
  echo '{{"ok":true,"draining":false,"server_version":"1.0.0"}}'
  exit 0
fi
echo 200
exit 0
"""
    )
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
        "basebackup_log": basebackup_log,
        "incr_script": incr_script,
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
run_deploy_main --local-build {args}
"""
    env = {
        "PATH": f"{ctx['fake_bin']}:/bin:/usr/bin",
        "HOME": str(tmp_path),
        "DALTON_REPO_ROOT": str(ctx["repo"]),
        "DALTON_PG_BACKUP_LOG": str(ctx["backup_log"]),
        "DALTON_PG_BASEBACKUP_LOG": str(ctx["basebackup_log"]),
        "DALTON_PG_BASEBACKUP_DETAIL_LOG": str(tmp_path / "pg-basebackup-detail.log"),
        "DALTON_PG_INCREMENTAL_BACKUP_SCRIPT": str(ctx["incr_script"]),
        "DALTON_DEPLOY_BACKUP_POLL_S": "0",
        "DALTON_ALEMBIC_QUERY_RETRY_DELAY_S": "0",
        "DALTON_DRAIN_DEADLINE_MIN": "15",
        "DALTON_DRAIN_POLL_S": "1",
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
                "due_automations": 3,
                "parked_automations": 1,
                "claimed_pending_automations": 0,
                "running_automations": 0,
                "pending_automations": 4,
                "active_automations": 0,
                "in_progress_outbox_notifications": 0,
                "idle": True,
                "in_progress_items": [],
            }
        ],
    )

    res = _run_deploy(ctx, tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr

    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert "wait_backend_idle" not in events
    idx_backup = next(i for i, e in enumerate(events) if e.startswith("pg_incremental_backup:"))
    idx_fe = events.index("frontend_build")
    idx_drain_start = next(i for i, e in enumerate(events) if e.startswith("drain:start:"))
    idx_drain_status = next(i for i, e in enumerate(events) if e.startswith("drain:status:"))
    idx_mark_restarting = next(i for i, e in enumerate(events) if e.startswith("pg:mark_restarting:"))
    idx_restart = next(i for i, e in enumerate(events) if e.startswith("docker:restart:"))
    idx_drain_stop = next(i for i, e in enumerate(events) if e.startswith("pg:drain_stop:"))

    assert idx_backup < idx_fe < idx_drain_start < idx_drain_status < idx_mark_restarting < idx_restart < idx_drain_stop
    assert any("--drain-id deploy-" in e and "--heartbeat-ttl-seconds 120" in e for e in events if e.startswith("drain:start:"))
    assert any("--heartbeat-drain-id deploy-" in e for e in events if e.startswith("drain:status:"))
    assert "backend drain idle (conversations=0, subagents=0, claimed_automations=0, running_automations=0, outbox_notifications=0" in res.stdout
    assert "backend drain stopped" in res.stdout


def test_deploy_drain_mode_outbox_and_claimed_pending_block_idle_then_list_interrupted(
    tmp_path: Path,
) -> None:
    ctx = _setup_drain_deploy_env(
        tmp_path,
        drain_statuses=[
            # Poll 1: in_progress_outbox_notifications=1 ALONE must keep drain waiting
            {
                "draining": True,
                "expired": False,
                "remaining_seconds": 30,
                "in_progress_conversations": 0,
                "in_progress_subagents": 0,
                "due_automations": 2,
                "parked_automations": 0,
                "claimed_pending_automations": 0,
                "running_automations": 0,
                "pending_automations": 2,
                "active_automations": 0,
                "in_progress_outbox_notifications": 1,
                "idle": False,
                "in_progress_items": [],
            },
            # Poll 2: wait deadline reached (draining=True under lease grace, expired=True)
            {
                "draining": True,
                "expired": True,
                "remaining_seconds": 0,
                "in_progress_conversations": 1,
                "in_progress_subagents": 1,
                "due_automations": 3,
                "parked_automations": 0,
                "claimed_pending_automations": 1,
                "running_automations": 0,
                "pending_automations": 3,
                "active_automations": 1,
                "in_progress_outbox_notifications": 1,
                "idle": False,
                "in_progress_items": [
                    {
                        "kind": "conversation",
                        "user": "Alice",
                        "title": "TSMC Earnings Model",
                        "started_at": "2026-11-30T13:45:00+00:00",
                    },
                    {
                        "kind": "automation",
                        "status": "pending",
                        "user": "system:dalton-company",
                        "title": "Morning Semi Digest",
                        "started_at": "2026-11-30T13:50:00+00:00",
                    },
                    {
                        "kind": "outbox:wakeup",
                        "user": "Alice",
                        "title": "NVDA Wakeup",
                        "started_at": "2026-11-30T13:51:00+00:00",
                    },
                ],
            },
        ],
    )

    res = _run_deploy(ctx, tmp_path, extra_env={"DALTON_DRAIN_DEADLINE_MIN": "5"})
    assert res.returncode == 0, res.stdout + res.stderr

    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert sum(1 for e in events if e.startswith("drain:status:")) == 2
    assert "backend drain deadline reached (5m) with in-progress work remaining" in res.stdout
    assert "interrupted [conversation] user=Alice title=TSMC Earnings Model" in res.stdout
    assert "interrupted [automation:pending] user=system:dalton-company title=Morning Semi Digest" in res.stdout
    assert "interrupted [outbox:wakeup] user=Alice title=NVDA Wakeup" in res.stdout


def test_deploy_drain_runs_after_bridge_and_immediately_before_backend_restart(
    tmp_path: Path,
) -> None:
    ctx = _setup_drain_deploy_env(
        tmp_path,
        bridge_mode=True,
        drain_statuses=[
            {
                "draining": True,
                "expired": False,
                "remaining_seconds": 800,
                "in_progress_conversations": 0,
                "in_progress_subagents": 0,
                "due_automations": 0,
                "parked_automations": 0,
                "claimed_pending_automations": 0,
                "running_automations": 0,
                "pending_automations": 0,
                "active_automations": 0,
                "in_progress_outbox_notifications": 0,
                "idle": True,
                "in_progress_items": [],
            }
        ],
    )

    res = _run_deploy(ctx, tmp_path, args="--bridge")
    assert res.returncode == 0, res.stdout + res.stderr

    events = Path(ctx["events_trace"]).read_text().splitlines()
    idx_rh_health = events.index("curl:research_host_health")
    idx_bridge_ks = next(
        i for i, e in enumerate(events) if "researchdata-bridge" in e and e.startswith("launchctl:kickstart ")
    )
    idx_bridge_health = events.index("curl:bridge_health")
    idx_drain_start = next(i for i, e in enumerate(events) if e.startswith("drain:start:"))
    idx_restart = next(i for i, e in enumerate(events) if e.startswith("docker:restart:"))

    assert idx_rh_health < idx_bridge_ks < idx_bridge_health < idx_drain_start < idx_restart


def test_deploy_drain_start_failure_aborts_without_restarting_and_timeout_after_commit_recovers(
    tmp_path: Path,
) -> None:
    # Case A: start fails all 3 attempts (not active in PG) -> cleans up by drain_id, reverts, never restarts backend
    ctx_fail = _setup_drain_deploy_env(
        tmp_path / "fail",
        drain_statuses=[],
        drain_start_rc=1,
        pg_drain_active_on_check=False,
    )
    (tmp_path / "fail").mkdir(exist_ok=True)
    res_fail = _run_deploy(ctx_fail, tmp_path / "fail")
    assert res_fail.returncode != 0
    events_fail = Path(ctx_fail["events_trace"]).read_text().splitlines()
    assert sum(1 for e in events_fail if e.startswith("drain:start:")) == 3
    assert any(e.startswith("pg:drain_stop:") for e in events_fail)
    assert not any(e.startswith("docker:restart:") for e in events_fail)
    assert "refusing to restart without pausing claims" in res_fail.stderr

    # Case B: start times out (rc=124) AFTER committing in PG -> confirmed active and proceeds normally
    ctx_commit = _setup_drain_deploy_env(
        tmp_path / "commit",
        drain_statuses=[
            {
                "draining": True,
                "expired": False,
                "remaining_seconds": 800,
                "in_progress_conversations": 0,
                "in_progress_subagents": 0,
                "claimed_pending_automations": 0,
                "running_automations": 0,
                "pending_automations": 0,
                "in_progress_outbox_notifications": 0,
                "idle": True,
                "in_progress_items": [],
            }
        ],
        drain_start_rc=124,
        pg_drain_active_on_check=True,
    )
    (tmp_path / "commit").mkdir(exist_ok=True)
    res_commit = _run_deploy(ctx_commit, tmp_path / "commit")
    assert res_commit.returncode == 0, res_commit.stdout + res_commit.stderr
    assert "confirmed active in postgres after start rc=124" in res_commit.stdout
    events_commit = Path(ctx_commit["events_trace"]).read_text().splitlines()
    assert any(e.startswith("docker:restart:") for e in events_commit)
    assert any(e.startswith("pg:drain_stop:") for e in events_commit)


def test_deploy_drain_rejects_zero_poll_s_and_falls_back_to_30s(tmp_path: Path) -> None:
    ctx = _setup_drain_deploy_env(
        tmp_path,
        drain_statuses=[
            {
                "draining": True,
                "expired": False,
                "remaining_seconds": 890,
                "in_progress_conversations": 0,
                "in_progress_subagents": 0,
                "claimed_pending_automations": 0,
                "running_automations": 0,
                "pending_automations": 0,
                "in_progress_outbox_notifications": 0,
                "idle": True,
                "in_progress_items": [],
            }
        ],
    )
    res = _run_deploy(ctx, tmp_path, extra_env={"DALTON_DRAIN_POLL_S": "0"})
    assert res.returncode == 0, res.stdout + res.stderr
    assert "invalid DALTON_DRAIN_POLL_S='0'; falling back to 30s" in res.stderr
    assert "poll=30s" in res.stdout


def test_deploy_drain_never_queries_past_budget_and_treats_status_failure_as_busy(
    tmp_path: Path,
) -> None:
    trace_file = tmp_path / "fail_busy.trace"
    trace_file.write_text("")
    tick_file = tmp_path / "mono.tick"
    tick_file.write_text("0\n")
    call_file = tmp_path / "status.call"
    call_file.write_text("0\n")

    script = f"""
set -uo pipefail
DALTON_DEPLOY_LIB_ONLY=1
source "{_DEPLOY_SCRIPT}"
TARGET="abcdef1234567890"
DRAIN_DEADLINE_MIN=1
DRAIN_POLL_S=1
sleep() {{ :; }}
_run_cmd_bounded_timeout() {{
  if [[ "$*" == *"State.Running"* ]]; then
    echo "true"
    return 0
  fi
  return 0
}}
_monotonic_now_s() {{
  local t
  t=$(cat "{tick_file}")
  echo $((t + 5)) > "{tick_file}"
  echo "$t"
}}
_backend_drain_cmd_timeout() {{
  shift
  local sub="$1"
  echo "cmd:${{sub}}" >> "{trace_file}"
  if [ "$sub" = "start" ]; then
    echo '{{"draining": true}}'
    return 0
  elif [ "$sub" = "status" ]; then
    local c
    c=$(( $(cat "{call_file}") + 1 ))
    echo "$c" > "{call_file}"
    if [ "$c" -eq 1 ]; then
      echo '{{"draining":true,"expired":false,"remaining_seconds":50,"in_progress_conversations":1,"in_progress_subagents":0,"claimed_pending_automations":0,"running_automations":0,"pending_automations":0,"in_progress_outbox_notifications":0,"in_progress_items":[{{"kind":"conversation","user":"Carol","title":"Chip Cycle","started_at":"2026-11-30T14:00:00Z"}}]}}'
      return 0
    elif [ "$c" -eq 2 ]; then
      return 124
    else
      echo "not-json-garbage"
      return 0
    fi
  fi
  return 0
}}
_mark_backend_drain_restarting() {{
  echo "mark_restarting" >> "{trace_file}"
}}
_drain_backend_before_restart
"""
    res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stdout + res.stderr
    calls = trace_file.read_text().splitlines()
    # Did NOT bail out early on timeout (call 2) or bad JSON (call 3); stopped cleanly at budget with last known item
    assert calls.count("cmd:status") >= 3
    assert "treating as busy" in res.stderr
    assert "interrupted [conversation] user=Carol title=Chip Cycle started_at=2026-11-30T14:00:00Z" in res.stdout
    assert calls[-1] == "mark_restarting"

    # Strict zero-query-past-budget check: when wall_rem <= 0 at loop top, zero extra status calls occur
    trace2 = tmp_path / "budget_stop.trace"
    trace2.write_text("")
    tick2 = tmp_path / "mono2.tick"
    tick2.write_text("0\n")
    script2 = f"""
set -uo pipefail
DALTON_DEPLOY_LIB_ONLY=1
source "{_DEPLOY_SCRIPT}"
TARGET="abcdef1234567890"
DRAIN_DEADLINE_MIN=1
DRAIN_POLL_S=1
sleep() {{
  # Simulate sleep reaching exact budget deadline
  echo "65" > "{tick2}"
}}
_run_cmd_bounded_timeout() {{
  if [[ "$*" == *"State.Running"* ]]; then
    echo "true"
    return 0
  fi
  return 0
}}
_monotonic_now_s() {{
  cat "{tick2}"
}}
_backend_drain_cmd_timeout() {{
  shift
  local sub="$1"
  echo "cmd:${{sub}}" >> "{trace2}"
  if [ "$sub" = "start" ]; then
    echo '{{"draining": true}}'
    return 0
  elif [ "$sub" = "status" ]; then
    echo '{{"draining":true,"expired":false,"remaining_seconds":40,"in_progress_conversations":1,"in_progress_subagents":0,"claimed_pending_automations":0,"running_automations":0,"pending_automations":0,"in_progress_outbox_notifications":0,"in_progress_items":[{{"kind":"conversation","user":"Dan","title":"Last Known","started_at":"2026-11-30T14:10:00Z"}}]}}'
    return 0
  fi
  return 0
}}
_mark_backend_drain_restarting() {{
  echo "mark_restarting" >> "{trace2}"
}}
_drain_backend_before_restart
"""
    res2 = subprocess.run(["bash", "-c", script2], capture_output=True, text=True, check=False)
    assert res2.returncode == 0, res2.stdout + res2.stderr
    assert trace2.read_text().splitlines() == ["cmd:start", "cmd:status", "mark_restarting"]
    assert "interrupted [conversation] user=Dan title=Last Known started_at=2026-11-30T14:10:00Z" in res2.stdout


def test_deploy_drain_first_rollout_fallback_lists_interrupted_items_and_recovers_on_idle(
    tmp_path: Path,
) -> None:
    ctx = _setup_drain_deploy_env(
        tmp_path,
        drain_start_rc=3,
        drain_statuses=[],
        fallback_psql_responses=[
            "COUNTS|1|0|0|0|0\nITEM|conversation|Alice|Legacy Work|2026-11-30T14:00:00Z",
            "COUNTS|0|0|0|0|0",
        ],
    )
    res = _run_deploy(ctx, tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "falling back to bounded readonly idle wait" in res.stderr
    assert "backend fallback idle" in res.stdout
    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert "pg:fallback_idle:#1" in events
    assert "pg:fallback_idle:#2" in events
    assert not any(e.startswith("drain:status:") for e in events)
    assert any(e.startswith("docker:restart:") for e in events)

    # Also verify fallback prints last interrupted item at deadline
    fb_script = f"""
set -uo pipefail
DALTON_DEPLOY_LIB_ONLY=1
source "{_DEPLOY_SCRIPT}"
sleep() {{ echo "70" > "{tmp_path}/fb.tick"; }}
echo "0" > "{tmp_path}/fb.tick"
_monotonic_now_s() {{ cat "{tmp_path}/fb.tick"; }}
_run_cmd_bounded_timeout() {{
  printf 'COUNTS|1|0|0|0|0\\nITEM|conversation|Eve|Legacy Deadline Item|2026-11-30T14:00:00Z\\n'
  return 0
}}
_fallback_readonly_drain_wait 60 1 1
"""
    res_fb = subprocess.run(["bash", "-c", fb_script], capture_output=True, text=True, check=False)
    assert res_fb.returncode == 0, res_fb.stdout + res_fb.stderr
    assert "interrupted [conversation] user=Eve title=Legacy Deadline Item started_at=2026-11-30T14:00:00Z" in res_fb.stdout


def test_deploy_drain_stop_uses_independent_postgres_retries_and_preserves_flag_on_total_failure(
    tmp_path: Path,
) -> None:
    ctx = _setup_drain_deploy_env(
        tmp_path,
        drain_statuses=[
            {
                "draining": True,
                "expired": False,
                "remaining_seconds": 800,
                "in_progress_conversations": 0,
                "in_progress_subagents": 0,
                "claimed_pending_automations": 0,
                "running_automations": 0,
                "pending_automations": 0,
                "in_progress_outbox_notifications": 0,
                "idle": True,
                "in_progress_items": [],
            }
        ],
        pg_stop_fail_attempts=1,
        backend_stop_fails=True,
    )
    res = _run_deploy(ctx, tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert any(e.startswith("pg:drain_stop:#1:") for e in events)
    assert any(e.startswith("pg:drain_stop:#2:") for e in events)
    assert "via=postgres" in res.stdout

    # Revert path clears drain even if backend restart fails
    ctx_rev = _setup_drain_deploy_env(
        tmp_path / "rev",
        drain_statuses=[
            {
                "draining": True,
                "expired": False,
                "remaining_seconds": 800,
                "in_progress_conversations": 0,
                "in_progress_subagents": 0,
                "claimed_pending_automations": 0,
                "running_automations": 0,
                "pending_automations": 0,
                "in_progress_outbox_notifications": 0,
                "idle": True,
                "in_progress_items": [],
            }
        ],
        fail_post_drain_step=True,
        backend_stop_fails=True,
    )
    (tmp_path / "rev").mkdir(exist_ok=True)
    res_rev = _run_deploy(ctx_rev, tmp_path / "rev")
    assert res_rev.returncode != 0
    rev_events = Path(ctx_rev["events_trace"]).read_text().splitlines()
    assert any(e.startswith("drain:start:") for e in rev_events)
    assert any(e.startswith("pg:drain_stop:#1:") for e in rev_events)

    # Total failure across all 3 attempts keeps BACKEND_DRAIN_STARTED=1 and logs manual SQL
    script_fail = f"""
set -uo pipefail
DALTON_DEPLOY_LIB_ONLY=1
source "{_DEPLOY_SCRIPT}"
BACKEND_DRAIN_STARTED=1
BACKEND_DRAIN_ID="deploy-test-999"
_stop_backend_drain_via_postgres() {{ echo "pg down"; return 1; }}
_backend_drain_cmd_timeout() {{ echo "backend down"; return 1; }}
sleep() {{ :; }}
rc=0
_stop_backend_drain || rc=$?
echo "FINAL_RC=$rc FLAG=$BACKEND_DRAIN_STARTED"
"""
    res_fail = subprocess.run(["bash", "-c", script_fail], capture_output=True, text=True, check=False)
    assert "FINAL_RC=1 FLAG=1" in res_fail.stdout
    assert "failed to clear backend drain mode after 3 attempts" in res_fail.stderr
    assert "UPDATE dalton_backend_drain SET draining = FALSE" in res_fail.stderr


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


def test_standalone_upgrade_drain_helpers_hardening_and_exit_cleanup(tmp_path: Path) -> None:
    upgrade_script = _REPO_ROOT / "scripts/standalone/upgrade.sh"
    src = upgrade_script.read_text(encoding="utf-8")
    assert "stop_backend_drain_if_started" in src[src.index("cleanup() {") : src.index("trap cleanup EXIT")]

    start_marker = "sanitize_drain_token() {\n"
    end_marker = "\nif ! drain_backend_before_stop; then\n"
    helper_block = src[src.index(start_marker) : src.index(end_marker)]

    statuses_file = tmp_path / "up_statuses.jsonl"
    statuses_file.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "draining": True,
                        "expired": False,
                        "remaining_seconds": 60,
                        "in_progress_conversations": 0,
                        "in_progress_subagents": 0,
                        "claimed_pending_automations": 0,
                        "running_automations": 0,
                        "pending_automations": 1,
                        "in_progress_outbox_notifications": 1,
                        "idle": False,
                        "in_progress_items": [],
                    }
                ),
                json.dumps(
                    {
                        "draining": True,
                        "expired": True,
                        "remaining_seconds": 0,
                        "in_progress_conversations": 1,
                        "in_progress_subagents": 0,
                        "claimed_pending_automations": 1,
                        "running_automations": 0,
                        "pending_automations": 1,
                        "in_progress_outbox_notifications": 0,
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
err() {{ echo "ERR: $*" >&2; }}
MIG_DB_USER="postgres"
MIG_DB_NAME="postgres"
BACKEND_DRAIN_STARTED=0
BACKEND_DRAIN_ID=""
BACKEND_DRAIN_TARGET="default"
sleep() {{ :; }}
compose_cmd_timeout() {{
  shift
  if [[ "$1" == "ps" ]]; then
    echo "backend"
    return 0
  fi
  if [[ "$1" == "exec" ]]; then
    if [[ "$*" == *"DALTON_DRAIN_STOPPED"* ]]; then
      echo "upgrade_pg:stop" >> "{trace_file}"
      echo "DALTON_DRAIN_STOPPED"
      return 0
    fi
    if [[ "$*" == *"DALTON_DRAIN_RESTARTING"* ]]; then
      echo "upgrade_pg:mark_restarting" >> "{trace_file}"
      echo "DALTON_DRAIN_RESTARTING"
      return 0
    fi
    local subcmd=""
    for tok in "$@"; do
      case "$tok" in
        start|status|stop|mark-restarting) subcmd="$tok"; break ;;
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
    fi
  fi
  return 0
}}
{helper_block}
trap 'stop_backend_drain_if_started || true' EXIT
DALTON_DRAIN_DEADLINE_MIN=3
DALTON_DRAIN_POLL_S=0
drain_backend_before_stop
exit 1
"""
    res = subprocess.run(["bash", "-c", runner], capture_output=True, text=True, check=False)
    assert res.returncode == 1
    assert "Invalid DALTON_DRAIN_POLL_S='0'; falling back to 30s." in res.stdout
    assert "Backend drain deadline reached (3m)" in res.stdout
    assert "interrupted [conversation] user=Bob title=Standalone Macro Review started_at=2026-11-30T14:00:00+00:00" in res.stdout
    assert "Backend drain mode cleared" in res.stdout
    assert trace_file.read_text().splitlines() == [
        "upgrade_drain:start",
        "upgrade_drain:status",
        "upgrade_drain:status",
        "upgrade_pg:mark_restarting",
        "upgrade_pg:stop",
    ]

    # Medium 2: readonly fallback SQL lists claimed outbox notifications alongside counts in both scripts
    deploy_src = _DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assert "SELECT 'ITEM|outbox:'" in deploy_src
    assert "SELECT 'ITEM|outbox:'" in src

    # R6 Codex Medium 1: exhausted monotonic budget still executes mark-restarting in both deploy_main.sh and upgrade.sh
    budget_trace = tmp_path / "budget_mark.trace"
    budget_trace.write_text("")
    budget_script = f"""
set -uo pipefail
DALTON_DEPLOY_LIB_ONLY=1
source "{_DEPLOY_SCRIPT}"
BACKEND_DRAIN_STARTED=1
BACKEND_DRAIN_ID="deploy-budget-1"
_monotonic_now_s() {{ echo 100; }}
_run_cmd_bounded_timeout() {{ echo "pg_called:$1" >> "{budget_trace}"; echo "DALTON_DRAIN_RESTARTING"; return 0; }}
_backend_drain_cmd_timeout() {{ echo "cli_called:$1" >> "{budget_trace}"; return 0; }}
_mark_backend_drain_restarting 100
"""
    res_b1 = subprocess.run(["bash", "-c", budget_script], capture_output=True, text=True, check=False)
    assert res_b1.returncode == 0
    assert budget_trace.read_text().splitlines() == ["pg_called:4"]

    budget_up_trace = tmp_path / "budget_up_mark.trace"
    budget_up_trace.write_text("")
    budget_up_script = f"""
set -euo pipefail
info() {{ :; }}; ok() {{ :; }}; warn() {{ :; }}; err() {{ echo "$*" >&2; }}
MIG_DB_USER="postgres"; MIG_DB_NAME="postgres"
BACKEND_DRAIN_STARTED=1; BACKEND_DRAIN_ID="upgrade-budget-1"; BACKEND_DRAIN_TARGET="default"
compose_cmd_timeout() {{ echo "compose_called:$1" >> "{budget_up_trace}"; echo "DALTON_DRAIN_RESTARTING"; return 0; }}
{helper_block}
drain_monotonic_now_s() {{ echo 100; }}
mark_backend_drain_restarting 100
"""
    res_b2 = subprocess.run(["bash", "-c", budget_up_script], capture_output=True, text=True, check=False)
    assert res_b2.returncode == 0
    assert budget_up_trace.read_text().splitlines() == ["compose_called:4"]

    # High 5: upgrade.sh retries `compose ps` up to 3 times on non-zero exit and aborts instead of skipping drain
    ps_trace = tmp_path / "ps_fail.trace"
    ps_trace.write_text("")
    ps_fail_runner = f"""
set -euo pipefail
info() {{ echo "INFO: $*"; }}; ok() {{ echo "OK: $*"; }}; warn() {{ echo "WARN: $*"; }}; err() {{ echo "ERR: $*" >&2; }}
MIG_DB_USER="postgres"; MIG_DB_NAME="postgres"
BACKEND_DRAIN_STARTED=0; BACKEND_DRAIN_ID=""; BACKEND_DRAIN_TARGET="default"
sleep() {{ :; }}
compose_cmd_timeout() {{
  shift
  if [[ "$1" == "ps" ]]; then
    echo "ps_attempt" >> "{ps_trace}"
    return 124
  fi
  return 0
}}
{helper_block}
drain_backend_before_stop
"""
    res_ps = subprocess.run(["bash", "-c", ps_fail_runner], capture_output=True, text=True, check=False)
    assert res_ps.returncode == 1
    assert ps_trace.read_text().splitlines() == ["ps_attempt", "ps_attempt", "ps_attempt"]
    assert "Could not confirm whether backend is running after 3 attempts" in res_ps.stderr


def test_drain_full_deadline_marks_restarting_within_last_budget_in_both_scripts(
    tmp_path: Path,
) -> None:
    """R6 Codex Medium 1: full deadline wait marks phase=restarting inside the final in-budget poll before restarting."""
    # Case A: deploy_main.sh (deadline=1m=60s, poll=30s)
    # t=0: start + poll1 (busy, rem=60) -> sleep 30 -> t=30
    # t=30: poll2 (busy, rem=30 <= poll_s) -> mark-restarting inside budget (takes 2s -> t=32) -> sleep remaining 28s -> t=60
    # t=60: loop top wall_rem=0 -> prints deadline reached + interrupted item, no extra status or duplicate mark-restarting
    d_trace = tmp_path / "deploy_full.trace"
    d_trace.write_text("")
    d_clock = tmp_path / "deploy_full.clock"
    d_clock.write_text("0\n")
    deploy_runner = f"""
set -uo pipefail
DALTON_DEPLOY_LIB_ONLY=1
source "{_DEPLOY_SCRIPT}"
TARGET="abcdef1234567890"
DRAIN_DEADLINE_MIN=1
DRAIN_POLL_S=30
_monotonic_now_s() {{ cat "{d_clock}"; }}
sleep() {{
  local s="${{1:-0}}" now
  now=$(cat "{d_clock}")
  echo "sleep:${{s}}@t=${{now}}" >> "{d_trace}"
  echo $(( now + s )) > "{d_clock}"
}}
_run_cmd_bounded_timeout() {{
  local t="$1"
  shift
  if [[ "$*" == *"State.Running"* ]]; then
    echo "true"
    return 0
  fi
  if [[ "$*" == *"DALTON_DRAIN_RESTARTING"* ]]; then
    local now
    now=$(cat "{d_clock}")
    echo "pg:mark_restarting:t=${{now}}:timeout=${{t}}" >> "{d_trace}"
    echo $(( now + 2 )) > "{d_clock}"
    echo "DALTON_DRAIN_RESTARTING"
    return 0
  fi
  return 0
}}
_backend_drain_cmd_timeout() {{
  shift
  local sub="$1" now rem
  now=$(cat "{d_clock}")
  echo "cmd:${{sub}}@t=${{now}}" >> "{d_trace}"
  if [ "$sub" = "start" ]; then
    echo '{{"draining": true}}'
    return 0
  elif [ "$sub" = "status" ]; then
    rem=$(( 60 - now ))
    printf '{{"draining":true,"expired":false,"remaining_seconds":%d,"in_progress_conversations":1,"in_progress_subagents":0,"claimed_pending_automations":0,"running_automations":0,"pending_automations":0,"in_progress_outbox_notifications":0,"in_progress_items":[{{"kind":"conversation","user":"Alice","title":"Long Run","started_at":"2026-12-01T00:00:00Z"}}]}}\\n' "$rem"
    return 0
  fi
  return 0
}}
_drain_backend_before_restart
"""
    res_d = subprocess.run(["bash", "-c", deploy_runner], capture_output=True, text=True, check=False)
    assert res_d.returncode == 0, res_d.stdout + res_d.stderr
    assert d_trace.read_text().splitlines() == [
        "cmd:start@t=0",
        "cmd:status@t=0",
        "sleep:30@t=0",
        "cmd:status@t=30",
        "pg:mark_restarting:t=30:timeout=4",
        "sleep:28@t=32",
    ]
    assert int(d_clock.read_text().strip()) == 60
    assert "backend drain deadline reached (1m) with in-progress work remaining" in res_d.stdout
    assert "interrupted [conversation] user=Alice title=Long Run" in res_d.stdout

    # Case B: standalone upgrade.sh (same 1m=60s deadline, poll=30s)
    upgrade_script = _REPO_ROOT / "scripts/standalone/upgrade.sh"
    src = upgrade_script.read_text(encoding="utf-8")
    helper_block = src[
        src.index("sanitize_drain_token() {\n") : src.index("\nif ! drain_backend_before_stop; then\n")
    ]
    u_trace = tmp_path / "upgrade_full.trace"
    u_trace.write_text("")
    u_clock = tmp_path / "upgrade_full.clock"
    u_clock.write_text("0\n")
    upgrade_runner = f"""
set -euo pipefail
info() {{ echo "INFO: $*"; }}
ok() {{ echo "OK: $*"; }}
warn() {{ echo "WARN: $*"; }}
err() {{ echo "ERR: $*" >&2; }}
MIG_DB_USER="postgres"
MIG_DB_NAME="postgres"
BACKEND_DRAIN_STARTED=0
BACKEND_DRAIN_ID=""
BACKEND_DRAIN_TARGET="default"
sleep() {{
  local s="${{1:-0}}" now
  now=$(cat "{u_clock}")
  echo "sleep:${{s}}@t=${{now}}" >> "{u_trace}"
  echo $(( now + s )) > "{u_clock}"
}}
compose_cmd_timeout() {{
  local t="$1"
  shift
  if [[ "$1" == "ps" ]]; then
    echo "backend"
    return 0
  fi
  if [[ "$1" == "exec" ]]; then
    local now rem
    now=$(cat "{u_clock}")
    if [[ "$*" == *"DALTON_DRAIN_RESTARTING"* ]]; then
      echo "pg:mark_restarting:t=${{now}}:timeout=${{t}}" >> "{u_trace}"
      echo $(( now + 2 )) > "{u_clock}"
      echo "DALTON_DRAIN_RESTARTING"
      return 0
    fi
    local subcmd=""
    for tok in "$@"; do
      case "$tok" in
        start|status|stop|mark-restarting) subcmd="$tok"; break ;;
      esac
    done
    echo "cmd:${{subcmd}}@t=${{now}}" >> "{u_trace}"
    if [[ "$subcmd" == "start" ]]; then
      echo '{{"draining": true}}'
      return 0
    elif [[ "$subcmd" == "status" ]]; then
      rem=$(( 60 - now ))
      printf '{{"draining":true,"expired":false,"remaining_seconds":%d,"in_progress_conversations":1,"in_progress_subagents":0,"claimed_pending_automations":0,"running_automations":0,"pending_automations":0,"in_progress_outbox_notifications":0,"in_progress_items":[{{"kind":"conversation","user":"Bob","title":"Upgrade Long Run","started_at":"2026-12-01T00:00:00Z"}}]}}\\n' "$rem"
      return 0
    fi
  fi
  return 0
}}
{helper_block}
drain_monotonic_now_s() {{ cat "{u_clock}"; }}
DALTON_DRAIN_DEADLINE_MIN=1
DALTON_DRAIN_POLL_S=30
drain_backend_before_stop
"""
    res_u = subprocess.run(["bash", "-c", upgrade_runner], capture_output=True, text=True, check=False)
    assert res_u.returncode == 0, res_u.stdout + res_u.stderr
    assert u_trace.read_text().splitlines() == [
        "cmd:start@t=0",
        "cmd:status@t=0",
        "sleep:30@t=0",
        "cmd:status@t=30",
        "pg:mark_restarting:t=30:timeout=4",
        "sleep:28@t=32",
    ]
    assert int(u_clock.read_text().strip()) == 60
    assert "Backend drain deadline reached (1m) with in-progress work remaining" in res_u.stdout
    assert "interrupted [conversation] user=Bob title=Upgrade Long Run" in res_u.stdout


def test_deploy_drain_skips_when_backend_stopped_or_missing_and_aborts_on_probe_error(
    tmp_path: Path,
) -> None:
    """R6 Codex Medium 2: stopped/missing backend skips drain start and proceeds to restart/recreate; probe failure aborts."""
    # Case A: backend container exists but is stopped (State.Running == false)
    stopped_dir = tmp_path / "stopped"
    stopped_dir.mkdir()
    ctx_stopped = _setup_drain_deploy_env(
        stopped_dir,
        drain_statuses=[],
        drain_start_rc=1,
        backend_running_probe="false",
    )
    res_stopped = _run_deploy(ctx_stopped, stopped_dir)
    assert res_stopped.returncode == 0, res_stopped.stdout + res_stopped.stderr
    events_stopped = Path(ctx_stopped["events_trace"]).read_text().splitlines()
    assert any(e.startswith("docker:inspect_running:") for e in events_stopped)
    assert not any(e.startswith("drain:") for e in events_stopped)
    assert not any(e.startswith("pg:drain_stop:") for e in events_stopped)
    assert any(e.startswith("docker:restart:") for e in events_stopped)
    assert "is not running; skipping drain and proceeding with start/recreate" in res_stopped.stdout

    # Case B: backend container does not exist (No such object)
    missing_dir = tmp_path / "missing"
    missing_dir.mkdir()
    ctx_missing = _setup_drain_deploy_env(
        missing_dir,
        drain_statuses=[],
        drain_start_rc=1,
        backend_running_probe="missing",
    )
    res_missing = _run_deploy(ctx_missing, missing_dir)
    assert res_missing.returncode == 0, res_missing.stdout + res_missing.stderr
    events_missing = Path(ctx_missing["events_trace"]).read_text().splitlines()
    assert any(e.startswith("docker:inspect_running:") for e in events_missing)
    assert not any(e.startswith("drain:") for e in events_missing)
    assert any(e.startswith("docker:restart:") for e in events_missing)
    assert "does not exist; skipping drain and proceeding with start/recreate" in res_missing.stdout

    # Case C: docker inspect fails (daemon unreachable / timeout) -> retries 3 times and aborts without restarting
    err_dir = tmp_path / "probe_err"
    err_dir.mkdir()
    ctx_err = _setup_drain_deploy_env(
        err_dir,
        drain_statuses=[],
        backend_running_probe="error",
    )
    res_err = _run_deploy(ctx_err, err_dir)
    assert res_err.returncode != 0
    events_err = Path(ctx_err["events_trace"]).read_text().splitlines()
    assert sum(1 for e in events_err if e.startswith("docker:inspect_running:")) == 3
    assert not any(e.startswith("drain:") for e in events_err)
    assert not any(e.startswith("docker:restart:") for e in events_err)
    assert "could not confirm whether backend container" in res_err.stderr
