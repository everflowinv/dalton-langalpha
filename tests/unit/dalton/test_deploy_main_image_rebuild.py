"""Unit tests for deploy_main.sh automatic backend Docker image rebuild hardening:
- skips image rebuild when Dockerfile build inputs are unchanged (including regular web/src/ edits)
- triggers rebuild for Python, Dockerfile, and chart-render stage inputs (web/package.json,
  web/pnpm-lock.yaml, web/pnpm-workspace.yaml, web/patches/, web/postcss.config.js,
  web/tsconfig*.json, web/scripts/react-plugins.ts)
- uses one explicit Compose project & file set (-p <proj> -f docker-compose.yml -f docker-compose.dalton.yml)
  across build, import check, pre-recreate config check, forward recreate, and revert recreate
- verifies backend & crawler resolved images via `docker compose config --format json` over stdin
  (extracts only project/service/image fields; never leaks credentials in process argv, bash -x
  xtrace, or diagnostics; fails closed on config error or missing/mismatched service image)
- writes pending image state file (PRE_FF, TARGET, candidate tag, rollback tag, started time)
  BEFORE fast-forwarding and removes it only after normal completion (latest promoted, backend &
  crawler recreated and healthy) or safe pre-container revert (live DB chains confirmed at PRE_FF)
- refuses deployment at startup without touching anything when pending state file exists, printing
  its contents and manual recovery steps
- builds candidate tag dalton-langalpha-backend:candidate-<TARGET[:12]>, verifies imports in a
  named container (dalton-import-check-<pid>) that is stopped & deleted on timeout or signal, and
  promotes to :latest inside a signal-deferred critical section
- non-image --recreate revert re-verifies old commit Compose config before touching containers
- enforces process-group timeout on stuck image build and import check, kills descendants, and
  releases the deploy lock
"""

from __future__ import annotations

import fcntl
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEPLOY_SCRIPT = _REPO_ROOT / "scripts/dalton/ops/prod/deploy_main.sh"
_DOCKER_BUILD_SCRIPT = _REPO_ROOT / "scripts/dalton/docker_build_backend.sh"
_TEST_COMPOSE_SECRET = "test-compose-internal-service-secret-998877"


def _is_lock_held(lock_file: Path) -> bool:
    if not lock_file.exists():
        return False
    fd = os.open(str(lock_file), os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
    finally:
        os.close(fd)


def _setup_image_deploy_env(
    tmp_path: Path,
    *,
    change_files: dict[str, str] | None = None,
    with_migration_change: bool = False,
    docker_build_fail: bool = False,
    import_check_fail: bool = False,
    crawler_health_fail: bool = False,
    compose_config_fail: bool = False,
    compose_config_fail_on_revert: bool = False,
    compose_config_services_fail: bool = False,
    compose_config_wrong_image: bool = False,
    compose_config_wrong_image_on_revert: bool = False,
    compose_project: str = "dalton-langalpha",
    db_unreadable_after_pre_check: bool = False,
    hang_on_build: bool = False,
    hang_on_import_check: bool = False,
    marker_on_build: Path | None = None,
    marker_on_import_check: Path | None = None,
    marker_on_promote_tag: Path | None = None,
    marker_on_frontend_build: Path | None = None,
    record_python_argv: Path | None = None,
    make_state_dir_readonly_after_import_check: bool = False,
    promote_tag_fail: bool = False,
    promote_tag_mutates_latest_before_error: bool = False,
    mutate_latest_id_on_build_fail: bool = False,
    import_check_inspect_daemon_fail: bool = False,
    import_check_rm_fail: bool = False,
    make_state_dir_readonly_before_cleanup: bool = False,
    repo_env_content: str | None = None,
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
    (seed / "libs/chartkit").mkdir(parents=True)
    (seed / "libs/chartkit/pyproject.toml").write_text('[project]\nname = "chartkit"\nversion = "0.1.0"\n')
    (seed / "web/patches").mkdir(parents=True)
    (seed / "web/scripts").mkdir(parents=True)
    (seed / "web/src").mkdir(parents=True)
    (seed / "web/package.json").write_text('{"name":"web","version":"1.0.0"}\n')
    (seed / "web/pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (seed / "web/pnpm-workspace.yaml").write_text("packages:\n  - .\n")
    (seed / "web/patches/base.patch").write_text("--- a/x\n+++ b/x\n")
    (seed / "web/postcss.config.js").write_text("export default {};\n")
    (seed / "web/tsconfig.json").write_text("{}\n")
    (seed / "web/scripts/react-plugins.ts").write_text("export const plugins = [];\n")
    (seed / "web/src/App.tsx").write_text("export function App() { return null; }\n")
    (seed / "deploy/dalton").mkdir(parents=True)
    (seed / "deploy/dalton/Caddyfile").write_text(
        ':8088 {\n  handle /__edge_health {\n    respond "dalton-edge-ok releases-v1" 200\n  }\n}\n'
    )
    (seed / "docker-compose.yml").write_text("services:\n  backend:\n    build:\n      context: .\n")
    (seed / "docker-compose.dalton.yml").write_text(
        "services:\n  crawler:\n    image: dalton-langalpha-backend\n  edge:\n    volumes:\n      - ./web/releases:/srv-releases:ro\n"
    )
    (seed / "pyproject.toml").write_text('[project]\nname = "dalton"\nversion = "1.0.0"\n')
    (seed / "uv.lock").write_text("version = 1\n")
    (seed / "scripts/dalton/Dockerfile.dalton").write_text("FROM python:3.13-slim\n")
    (seed / "app.py").write_text("v1\n")

    events_trace = tmp_path / "events.trace"
    docker_trace = tmp_path / "docker.trace"
    containers_dir = tmp_path / "daemon_containers"
    containers_dir.mkdir()
    images_file = tmp_path / "docker_images.list"
    images_file.write_text("dalton-langalpha-backend:latest=sha256:prebuild0001\n")
    flags_dir = tmp_path / "flags"
    flags_dir.mkdir()
    (flags_dir / "build_fail").write_text("1" if docker_build_fail else "0")
    (flags_dir / "import_fail").write_text("1" if import_check_fail else "0")
    (flags_dir / "db_unreadable_after_pre").write_text("1" if db_unreadable_after_pre_check else "0")
    (flags_dir / "hang_build").write_text("1" if hang_on_build else "0")
    (flags_dir / "hang_check").write_text("1" if hang_on_import_check else "0")
    (flags_dir / "marker_build").write_text(str(marker_on_build) if marker_on_build else "")
    (flags_dir / "marker_check").write_text(str(marker_on_import_check) if marker_on_import_check else "")
    (flags_dir / "marker_promote").write_text(str(marker_on_promote_tag) if marker_on_promote_tag else "")
    (flags_dir / "marker_fe").write_text(str(marker_on_frontend_build) if marker_on_frontend_build else "")
    (flags_dir / "ro_after_check").write_text("1" if make_state_dir_readonly_after_import_check else "0")
    (flags_dir / "promote_fail").write_text("1" if promote_tag_fail else "0")
    (flags_dir / "promote_mutate_before_fail").write_text("1" if promote_tag_mutates_latest_before_error else "0")
    (flags_dir / "mutate_latest_on_build_fail").write_text("1" if mutate_latest_id_on_build_fail else "0")
    (flags_dir / "inspect_daemon_fail").write_text("1" if import_check_inspect_daemon_fail else "0")
    (flags_dir / "import_rm_fail").write_text("1" if import_check_rm_fail else "0")
    (flags_dir / "ro_before_cleanup").write_text("1" if make_state_dir_readonly_before_cleanup else "0")
    build_child_pid_file = tmp_path / "build_child.pid"
    import_container_name_file = tmp_path / "import_container.name"

    shutil.copy2(_DEPLOY_SCRIPT, seed / "scripts/dalton/ops/prod/deploy_main.sh")
    shutil.copy2(_DOCKER_BUILD_SCRIPT, seed / "scripts/dalton/docker_build_backend.sh")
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
        f'#!/bin/bash\necho "wait_backend_idle:run" >> "{events_trace}"\nexit 0\n'
    )
    (seed / "scripts/dalton/ops/prod/wait_backend_idle.sh").chmod(0o755)
    (seed / "scripts/dalton/researchdata_bridge.py").write_text(
        "import sys\nif '--self-test' in sys.argv:\n    print('researchdata-bridge self-test ok')\n    sys.exit(0)\n"
    )
    (seed / "scripts/dalton/build_frontend_prod.sh").write_text(
        f"""#!/bin/bash
set -euo pipefail
echo "frontend_build:start" >> "{events_trace}"
_mfe="$(cat "{flags_dir}/marker_fe" 2>/dev/null || true)"
if [ -n "$_mfe" ]; then
  echo "ready" > "$_mfe"
  /bin/sleep 30
fi
out_dir="web/dist"
while [ $# -gt 0 ]; do
  case "$1" in
    --require-supabase) ;;
    --out-dir) out_dir="$2"; shift ;;
    --out-dir=*) out_dir="${{1#--out-dir=}}" ;;
  esac
  shift
done
mkdir -p "${{out_dir}}/assets" "${{out_dir}}/help"
echo '<!doctype html><div id="root">v2</div><script type="module" src="/assets/index-v2.js"></script>' > "${{out_dir}}/index.html"
echo '{{"build":"index-v2.js"}}' > "${{out_dir}}/version.json"
echo 'console.log("v2");' > "${{out_dir}}/assets/index-v2.js"
echo '<h1>Help</h1>' > "${{out_dir}}/help/index.html"
echo 'OK: Production bundle'
echo "frontend_build:end" >> "{events_trace}"
exit 0
"""
    )
    (seed / "scripts/dalton/check_public_edge.sh").write_text(
        f"""#!/bin/bash
if [ "$(cat "{flags_dir}/ro_before_cleanup" 2>/dev/null || echo 0)" = "1" ]; then
  chmod 0555 "{tmp_path}/locks"
fi
echo 'edge ok'
exit 0
"""
    )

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
        '<!doctype html><div id="root">v1</div><script type="module" src="/assets/index-v1.js"></script>\n'
    )
    (rel_v1 / "version.json").write_text('{"build":"index-v1.js"}\n')
    (rel_v1 / "assets/index-v1.js").write_text('console.log("v1");\n')
    (rel_v1 / "help/index.html").write_text("<h1>Help</h1>\n")
    (rel_v1 / ".deploy-own-assets").write_text("index-v1.js\n")
    os.symlink("v1-initial", repo / "web/releases/current")

    (repo / ".venv/bin").mkdir(parents=True, exist_ok=True)
    if record_python_argv is not None:
        py_wrap = (
            f"#!/bin/bash\n"
            f'printf "%s\\n" "$*" >> "{record_python_argv}"\n'
            f'exec "{sys.executable}" "$@"\n'
        )
        (repo / ".venv/bin/python").write_text(py_wrap, encoding="utf-8")
        (repo / ".venv/bin/python").chmod(0o755)
    else:
        (repo / ".venv/bin/python").symlink_to(sys.executable)
    if repo_env_content is not None:
        (repo / ".env").write_text(repo_env_content, encoding="utf-8")
    else:
        (repo / ".env").write_text(
            f"DALTON_HOST_PLATFORM=macos\nINTERNAL_SERVICE_TOKEN={_TEST_COMPOSE_SECRET}\n",
            encoding="utf-8",
        )

    # Push v2
    (seed / "app.py").write_text("v2\n")
    for rel_path, content in (change_files or {}).items():
        target = seed / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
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

    ts_seq_file = tmp_path / "ts.seq"
    ts_seq_file.write_text("0")
    (fake_bin / "date").write_text(
        f"""#!/bin/bash
set -euo pipefail
if [ "${{1:-}}" = "+%s" ]; then
  echo "1764150000"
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
"""
    )

    backup_log = tmp_path / "pg-backup.log"
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    backup_log.write_text(f"{now_str} ok  16G /backups/prev.dump\n")
    basebackup_log = tmp_path / "pg-basebackup.log"
    incr_script = tmp_path / "pg_incremental_backup.sh"
    full_dir = tmp_path / "pg-base/full-rebuild-root"
    incr_dir = tmp_path / "pg-base/incr-rebuild-deploy"
    incr_meta = tmp_path / "pg-base/meta"
    incr_script.write_text(
        f"""#!/bin/bash
set -euo pipefail
mkdir -p "{full_dir}" "{incr_dir}" "{incr_meta}"
printf '{{"PostgreSQL-Backup-Manifest-Version":2}}\\n' > "{full_dir}/backup_manifest"
_fsha="$(shasum -a 256 "{full_dir}/backup_manifest" | awk '{{print $1}}')"
printf '{{"backup_id":"full-rebuild-root","kind":"full","tag":"weekly","chain_full_id":"full-rebuild-root","parent_id":null,"verified":true,"manifest_sha256":"%s"}}\\n' "$_fsha" > "{incr_meta}/full-rebuild-root.json"
printf '{{"PostgreSQL-Backup-Manifest-Version":2}}\\n' > "{incr_dir}/backup_manifest"
_msha="$(shasum -a 256 "{incr_dir}/backup_manifest" | awk '{{print $1}}')"
printf '{{"backup_id":"incr-rebuild-deploy","kind":"incremental","tag":"deploy","chain_full_id":"full-rebuild-root","parent_id":"full-rebuild-root","verified":true,"manifest_sha256":"%s"}}\\n' "$_msha" > "{incr_meta}/incr-rebuild-deploy.json"
echo "{now_str} ok  32.0M {incr_dir} id=incr-rebuild-deploy kind=incremental tag=deploy verified=true"
""",
        encoding="utf-8",
    )
    incr_script.chmod(0o755)

    crawler_check_count = tmp_path / "crawler_check.count"
    crawler_check_count.write_text("0")
    db_query_count = tmp_path / "db_query.count"
    db_query_count.write_text("0")

    (fake_bin / "git").write_text(
        f"""#!/bin/bash
set -euo pipefail
if [ "${{1:-}}" = "fetch" ]; then
  echo "git:fetch" >> "{events_trace}"
elif [ "${{1:-}}" = "merge" ]; then
  if [ -f "{tmp_path}/locks/deploy_pending_image.state" ]; then
    echo "git:merge:state_present=1" >> "{events_trace}"
  else
    echo "git:merge:state_present=0" >> "{events_trace}"
  fi
elif [ "${{1:-}}" = "reset" ]; then
  echo "git:reset" >> "{events_trace}"
fi
exec "{real_git}" "$@"
"""
    )

    (fake_bin / "launchctl").write_text(
        f"""#!/bin/bash
set -euo pipefail
if [ "${{1:-}}" = "kickstart" ] && [[ "$*" == *"com.dalton.pg-backup"* ]]; then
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
fi
exit 1
"""
    )

    (fake_bin / "docker").write_text(
        f"""#!/bin/bash
set -euo pipefail
echo "docker:$*" >> "{docker_trace}"
case "${{1:-}}" in
  image)
    if [ "${{2:-}}" = "inspect" ]; then
      ref="${{@: -1}}"
      img_id=$(awk -F= -v r="$ref" '$1 == r {{ val=$2 }} END {{ print val }}' "{images_file}")
      if [ -n "$img_id" ]; then
        if [[ "$*" == *"--format"* ]] || [[ "$*" == *"-f"* ]]; then
          echo "$img_id"
        else
          echo "[{{\"Id\":\"${{img_id}}\"}}]"
        fi
        exit 0
      fi
      echo "Error: No such image: ${{ref}}" >&2
      exit 1
    fi
    ;;
  tag)
    src="${{2:-}}"
    dst="${{3:-}}"
    echo "docker:tag:${{src}}->${{dst}}" >> "{events_trace}"
    src_id=$(awk -F= -v r="$src" '$1 == r {{ val=$2 }} END {{ print val }}' "{images_file}")
    [ -n "$src_id" ] || src_id="sha256:unknown"
    if [[ "$src" == *":candidate-"* ]] && [ "$dst" = "dalton-langalpha-backend:latest" ]; then
      if [ "$(cat "{flags_dir}/promote_mutate_before_fail")" = "1" ]; then
        echo "${{dst}}=${{src_id}}" >> "{images_file}"
        echo "Error response from daemon: client connection reset after tag update" >&2
        exit 1
      fi
      if [ "$(cat "{flags_dir}/promote_fail")" = "1" ]; then
        echo "Error response from daemon: tag operation failed" >&2
        exit 1
      fi
    fi
    echo "${{dst}}=${{src_id}}" >> "{images_file}"
    _mp="$(cat "{flags_dir}/marker_promote" 2>/dev/null || true)"
    if [ -n "$_mp" ] && [[ "$src" == *":candidate-"* ]] && [ "$dst" = "dalton-langalpha-backend:latest" ]; then
      echo "ready" > "$_mp"
      /bin/sleep 0.4
    fi
    exit 0
    ;;
  restart)
    echo "docker:restart:$*" >> "{events_trace}"
    exit 0
    ;;
  stop)
    cname="${{@: -1}}"
    echo "docker:stop:${{cname}}" >> "{events_trace}"
    if [ -f "{containers_dir}/${{cname}}.state" ]; then
      echo "exited" > "{containers_dir}/${{cname}}.state"
      exit 0
    fi
    exit 1
    ;;
  kill)
    cname="${{@: -1}}"
    echo "docker:kill:${{cname}}" >> "{events_trace}"
    if [ -f "{containers_dir}/${{cname}}.state" ]; then
      echo "exited" > "{containers_dir}/${{cname}}.state"
      exit 0
    fi
    exit 1
    ;;
  rm)
    cname="${{@: -1}}"
    echo "docker:rm:${{cname}}" >> "{events_trace}"
    if [ "$(cat "{flags_dir}/import_rm_fail")" = "1" ]; then
      echo "Error response from daemon: cannot remove container ${{cname}}: device or resource busy" >&2
      exit 1
    fi
    rm -f "{containers_dir}/${{cname}}.state"
    exit 0
    ;;
  inspect)
    if [[ "$*" == *"dalton-import-check-"* ]]; then
      cname="${{@: -1}}"
      if [ "$(cat "{flags_dir}/inspect_daemon_fail")" = "1" ]; then
        echo "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?" >&2
        exit 1
      fi
      if [ -f "{containers_dir}/${{cname}}.state" ]; then
        cat "{containers_dir}/${{cname}}.state"
        exit 0
      fi
      echo "Error: No such object: ${{cname}}" >&2
      exit 1
    fi
    if [[ "$*" == *"com.docker.compose.project"* ]]; then
      echo "{compose_project}"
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
      qc=$(( $(cat "{db_query_count}") + 1 ))
      echo "$qc" > "{db_query_count}"
      if [ "$(cat "{flags_dir}/db_unreadable_after_pre")" = "1" ] && [ "$qc" -gt 2 ]; then
        echo "psql: connection refused" >&2
        exit 2
      fi
      echo "d040"
      exit 0
    elif [[ "$*" == *"alembic_version"* ]]; then
      qc=$(( $(cat "{db_query_count}") + 1 ))
      echo "$qc" > "{db_query_count}"
      if [ "$(cat "{flags_dir}/db_unreadable_after_pre")" = "1" ] && [ "$qc" -gt 2 ]; then
        echo "psql: connection refused" >&2
        exit 2
      fi
      echo "146"
      exit 0
    elif [[ "$*" == *"conversation_threads"* ]]; then
      echo "0"
      exit 0
    elif [[ "$*" == *"alembic.ini current"* ]]; then
      echo "d040 (head)"
      exit 0
    elif [[ "$*" == *"crawler:8100/health"* ]]; then
      cc=$(( $(cat "{crawler_check_count}") + 1 ))
      echo "$cc" > "{crawler_check_count}"
      if [ "{1 if crawler_health_fail else 0}" = "1" ] && [ "$cc" -le 21 ]; then
        echo "crawler health 000"
        exit 7
      fi
      echo "crawler health 200"
      exit 0
    fi
    ;;
  compose)
    if [[ "$*" == *" build "* ]] && [[ "$*" == *" backend" ]]; then
      # Extract candidate image from the temporary override file passed via -f
      cand_img=""
      prev=""
      for a in "$@"; do
        if [ "$prev" = "-f" ] && [ -f "$a" ] && grep -q 'candidate-' "$a" 2>/dev/null; then
          cand_img=$(awk '/image:/ {{gsub(/"/, "", $2); print $2; exit}}' "$a")
        fi
        prev="$a"
      done
      echo "docker:compose_build:args=$*:cand=${{cand_img}}:sha=${{BUILD_GIT_SHA:-}}:dirty=${{BUILD_GIT_DIRTY:-}}" >> "{events_trace}"
      _mb="$(cat "{flags_dir}/marker_build" 2>/dev/null || true)"
      if [ -n "$_mb" ]; then
        /bin/sleep 60 &
        echo "$!" > "{build_child_pid_file}"
        echo "ready" > "$_mb"
        wait
      fi
      if [ "$(cat "{flags_dir}/hang_build")" = "1" ]; then
        /bin/sleep 60 &
        echo "$!" > "{build_child_pid_file}"
        wait
      fi
      if [ "$(cat "{flags_dir}/build_fail")" = "1" ]; then
        if [ "$(cat "{flags_dir}/mutate_latest_on_build_fail")" = "1" ]; then
          echo "dalton-langalpha-backend:latest=sha256:drifted9999" >> "{images_file}"
        fi
        echo "ERROR: failed to solve: wheel build error" >&2
        exit 1
      fi
      if [ -n "$cand_img" ]; then
        echo "${{cand_img}}=sha256:cand-${{cand_img##*:}}" >> "{images_file}"
      fi
      echo "Successfully built ${{cand_img:-dalton-langalpha-backend:latest}}"
      exit 0
    elif [[ "$*" == *" run --rm --no-deps -T "* ]] && [[ "$*" == *"--entrypoint  -e PYTHONPATH=/app/src backend "* ]]; then
      cand_img=""
      cname=""
      prev=""
      for a in "$@"; do
        if [ "$prev" = "-f" ] && [ -f "$a" ] && grep -q 'candidate-' "$a" 2>/dev/null; then
          cand_img=$(awk '/image:/ {{gsub(/"/, "", $2); print $2; exit}}' "$a")
        fi
        if [ "$prev" = "--name" ]; then
          cname="$a"
        fi
        prev="$a"
      done
      if [ -n "$cname" ]; then
        echo "running" > "{containers_dir}/${{cname}}.state"
        echo "$cname" > "{import_container_name_file}"
      fi
      echo "docker:compose_run:cand=${{cand_img}}:name=${{cname}}:$*" >> "{events_trace}"
      _mc="$(cat "{flags_dir}/marker_check" 2>/dev/null || true)"
      if [ -n "$_mc" ]; then
        echo "ready" > "$_mc"
        /bin/sleep 30
      fi
      if [ "$(cat "{flags_dir}/hang_check")" = "1" ]; then
        /bin/sleep 30
      fi
      if [ "$(cat "{flags_dir}/import_fail")" = "1" ]; then
        if [ "$(cat "{flags_dir}/import_rm_fail")" != "1" ]; then
          [ -n "$cname" ] && rm -f "{containers_dir}/${{cname}}.state"
        fi
        echo "ModuleNotFoundError: No module named 'uvloop'" >&2
        exit 1
      fi
      if [ "$(cat "{flags_dir}/import_rm_fail")" != "1" ]; then
        [ -n "$cname" ] && rm -f "{containers_dir}/${{cname}}.state"
      fi
      if [ "$(cat "{flags_dir}/ro_after_check")" = "1" ]; then
        chmod 0555 "{tmp_path}/locks"
      fi
      exit 0
    elif [[ "$*" == *"config --services"* ]]; then
      if [ "{1 if compose_config_services_fail else 0}" = "1" ]; then
        echo "validating compose file failed" >&2
        exit 1
      fi
      echo "backend"
      echo "crawler"
      exit 0
    elif [[ "$*" == *"config --format json"* ]]; then
      cur_sha=$("{real_git}" -C "{repo}" rev-parse HEAD 2>/dev/null || true)
      is_reverted=0
      if [ "$cur_sha" = "{v1}" ] && grep -q "^git:reset$" "{events_trace}" 2>/dev/null; then
        is_reverted=1
      fi
      if [ "{1 if compose_config_fail else 0}" = "1" ] || {{ [ "$is_reverted" = "1" ] && [ "{1 if compose_config_fail_on_revert else 0}" = "1" ]; }}; then
        echo "yaml parse error in docker-compose.dalton.yml (INTERNAL_SERVICE_TOKEN={_TEST_COMPOSE_SECRET})" >&2
        exit 1
      fi
      if [ "{1 if compose_config_wrong_image else 0}" = "1" ] || {{ [ "$is_reverted" = "1" ] && [ "{1 if compose_config_wrong_image_on_revert else 0}" = "1" ]; }}; then
        cat <<JSON
{{"name":"{compose_project}","services":{{"backend":{{"image":"wrong-image:latest","environment":{{"INTERNAL_SERVICE_TOKEN":"{_TEST_COMPOSE_SECRET}"}}}},"crawler":{{"image":"dalton-langalpha-backend","environment":{{"INTERNAL_SERVICE_TOKEN":"{_TEST_COMPOSE_SECRET}"}}}},"edge":{{"volumes":["./web/releases:/srv-releases:ro"]}}}}}}
JSON
      else
        cat <<JSON
{{"name":"{compose_project}","services":{{"backend":{{"build":{{"context":"."}},"environment":{{"INTERNAL_SERVICE_TOKEN":"{_TEST_COMPOSE_SECRET}"}}}},"crawler":{{"image":"dalton-langalpha-backend","environment":{{"INTERNAL_SERVICE_TOKEN":"{_TEST_COMPOSE_SECRET}"}}}},"edge":{{"volumes":["./web/releases:/srv-releases:ro"]}}}}}}
JSON
      fi
      exit 0
    elif [[ "$*" == *" config"* ]]; then
      if [ "{1 if compose_config_fail else 0}" = "1" ] && [[ "$*" == *"-f docker-compose.yml -f docker-compose.dalton.yml"* ]]; then
        echo "yaml parse error in docker-compose.dalton.yml" >&2
        exit 1
      fi
      echo "name: {compose_project}"
      echo "services:"
      echo "  backend:"
      if [ "{1 if compose_config_wrong_image else 0}" = "1" ]; then
        echo "    image: wrong-image:latest"
      else
        echo "    build:"
        echo "      context: ."
      fi
      echo "  crawler:"
      echo "    image: dalton-langalpha-backend"
      echo "  edge:"
      echo "    volumes:"
      echo "      - ./web/releases:/srv-releases:ro"
      exit 0
    elif [[ "$*" == *" up "* ]]; then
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
        """#!/bin/bash
set -euo pipefail
if [[ "$*" == *":8000/health"* ]]; then
  echo "200"
  exit 0
fi
echo "UNEXPECTED_CURL:$*" >&2
exit 99
"""
    )
    (fake_bin / "uv").write_text("#!/bin/bash\nexit 0\n")
    (fake_bin / "pnpm").write_text("#!/bin/bash\nexit 0\n")
    (fake_bin / "sleep").write_text("#!/bin/bash\nexit 0\n")
    for name in ("date", "git", "launchctl", "docker", "curl", "uv", "pnpm", "sleep"):
        (fake_bin / name).chmod(0o755)
    if record_python_argv is not None:
        py3_wrap = (
            f"#!/bin/bash\n"
            f'printf "%s\\n" "$*" >> "{record_python_argv}"\n'
            f'exec "{sys.executable}" "$@"\n'
        )
        (fake_bin / "python3").write_text(py3_wrap, encoding="utf-8")
        (fake_bin / "python3").chmod(0o755)
    else:
        (fake_bin / "python3").symlink_to(sys.executable)

    lock_file = tmp_path / "locks/deploy_main.lock"
    return {
        "repo": repo,
        "v1": v1,
        "v2": v2,
        "fake_bin": fake_bin,
        "backup_log": backup_log,
        "basebackup_log": basebackup_log,
        "incr_script": incr_script,
        "lock_file": lock_file,
        "pending_state_file": lock_file.parent / "deploy_pending_image.state",
        "events_trace": events_trace,
        "docker_trace": docker_trace,
        "containers_dir": containers_dir,
        "import_container_name_file": import_container_name_file,
        "flags_dir": flags_dir,
        "build_child_pid_file": build_child_pid_file,
    }


def _deploy_env_dict(ctx: dict[str, Path | str], tmp_path: Path, extra_env: dict[str, str] | None = None) -> dict[str, str]:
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
        "DALTON_ALEMBIC_QUERY_RETRY_DELAY_S": "0",
    }
    if extra_env:
        env.update(extra_env)
    return env


def _run_deploy(
    ctx: dict[str, Path | str],
    tmp_path: Path,
    extra_env: dict[str, str] | None = None,
    args: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    repo = Path(ctx["repo"])
    cmd = ["bash", str(repo / "scripts/dalton/ops/prod/deploy_main.sh"), "--local-build", *(args or [])]
    return subprocess.run(cmd, env=_deploy_env_dict(ctx, tmp_path, extra_env), capture_output=True, text=True, check=False)


def test_no_image_rebuild_when_dependencies_and_chart_render_inputs_unchanged(tmp_path: Path) -> None:
    """Regular app.py and web/src/App.tsx edits do not trigger backend image rebuild."""
    ctx = _setup_image_deploy_env(
        tmp_path,
        change_files={"web/src/App.tsx": "export function App() { return 1; }\n"},
    )
    res = _run_deploy(ctx, tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "部署记录:" in res.stdout
    assert "image_rebuilt=0" in res.stdout
    assert not Path(ctx["pending_state_file"]).exists()

    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert not any(e.startswith("docker:tag:") for e in events)
    assert not any(e.startswith("docker:compose_build:") for e in events)
    assert not any(e.startswith("docker:compose_run:") for e in events)
    assert any(e.startswith("docker:restart:restart dalton-langalpha-backend-1") for e in events)
    assert any(e.startswith("docker:restart:restart dalton-langalpha-crawler-1") for e in events)


def test_image_rebuilt_for_python_and_chart_render_inputs_with_candidate_tag_and_explicit_compose(
    tmp_path: Path,
) -> None:
    """When Python deps, Dockerfile, or chart-render build inputs (web/package.json,
    web/pnpm-lock.yaml, web/pnpm-workspace.yaml, web/patches/, web/postcss.config.js,
    web/tsconfig.json, web/scripts/react-plugins.ts) change:
    1) tags dalton-langalpha-backend:latest -> rollback-<PRE_FF[:12]>
    2) builds candidate tag dalton-langalpha-backend:candidate-<TARGET[:12]> with explicit Compose project & files
    3) runs import check on the candidate tag using the same Compose project & files
    4) promotes candidate -> :latest ONLY after import check passes
    5) verifies backend & crawler via docker compose config, then force-recreates both with explicit Compose args
    6) removes pending image state file after recreate succeeds and records image_rebuilt=1."""
    for idx, changed in enumerate(
        (
            {"pyproject.toml": '[project]\nname = "dalton"\nversion = "1.1.0"\ndependencies = ["uvloop"]\n'},
            {"uv.lock": "version = 1\n# uvloop added\n"},
            {"scripts/dalton/Dockerfile.dalton": "FROM python:3.13-slim\nRUN true\n"},
            {"libs/chartkit/pyproject.toml": '[project]\nname = "chartkit"\nversion = "0.2.0"\n'},
            {"web/package.json": '{"name":"web","version":"1.0.1"}\n'},
            {"web/pnpm-lock.yaml": "lockfileVersion: '9.0'\n# dep bump\n"},
            {"web/pnpm-workspace.yaml": "packages:\n  - .\n  - packages/*\n"},
            {"web/patches/exceljs@4.4.0.patch": "--- a/e\n+++ b/e\n"},
            {"web/postcss.config.js": "export default { plugins: {} };\n"},
            {"web/tsconfig.json": '{"compilerOptions":{}}\n'},
            {"web/scripts/react-plugins.ts": "export const plugins = ['react'];\n"},
        )
    ):
        case_dir = tmp_path / f"case_{idx}"
        case_dir.mkdir()
        ctx = _setup_image_deploy_env(case_dir, change_files=changed)
        res = _run_deploy(ctx, case_dir)
        assert res.returncode == 0, f"case {idx} ({changed}) failed:\n{res.stdout}\n{res.stderr}"
        assert "部署记录:" in res.stdout
        assert "image_rebuilt=1" in res.stdout
        assert not Path(ctx["pending_state_file"]).exists()

        v1 = str(ctx["v1"])
        v2 = str(ctx["v2"])
        rollback_tag = f"dalton-langalpha-backend:rollback-{v1[:12]}"
        candidate_tag = f"dalton-langalpha-backend:candidate-{v2[:12]}"
        events = Path(ctx["events_trace"]).read_text().splitlines()

        assert "git:merge:state_present=1" in events, (
            f"State file must be persisted BEFORE git merge --ff-only (case {idx}): {events}"
        )
        idx_tag_rb = events.index(f"docker:tag:dalton-langalpha-backend:latest->{rollback_tag}")
        idx_build = next(
            i
            for i, e in enumerate(events)
            if e.startswith("docker:compose_build:")
            and f"cand={candidate_tag}" in e
            and "-p dalton-langalpha -f docker-compose.yml -f docker-compose.dalton.yml" in e
            and "--build-arg HTTP_PROXY=" in e
            and "--build-arg HTTPS_PROXY=" in e
            and "--build-arg http_proxy=" in e
            and "--build-arg https_proxy=" in e
            and "--build-arg ALL_PROXY=" in e
            and "--build-arg all_proxy=" in e
            and "--build-arg DALTON_PYPI_MIRROR=https://pypi.tuna.tsinghua.edu.cn/simple" in e
            and f"sha={v2[:8]}:" in e
        )
        idx_run = next(
            i
            for i, e in enumerate(events)
            if e.startswith(f"docker:compose_run:cand={candidate_tag}:name=dalton-import-check-")
            and "-p dalton-langalpha -f docker-compose.yml -f docker-compose.dalton.yml" in e
            and "uvloop" in e
            and "src.dalton.crawl_service" in e
            and "src.server.app" in e
        )
        idx_promote = events.index(f"docker:tag:{candidate_tag}->dalton-langalpha-backend:latest")
        idx_fe_start = events.index("frontend_build:start")
        idx_recreate = events.index(
            "docker:compose_up:compose -p dalton-langalpha -f docker-compose.yml -f docker-compose.dalton.yml up -d --no-deps --no-build --force-recreate backend crawler"
        )

        assert idx_tag_rb < idx_build < idx_run < idx_promote < idx_fe_start < idx_recreate, (
            f"Unexpected order for case {idx}: {events}"
        )
        assert not any(e.startswith("docker:restart:") for e in events)


def test_compose_config_failure_or_image_mismatch_aborts_before_touching_containers(tmp_path: Path) -> None:
    """Compose config parse failures or image mismatches abort before touching backend/crawler
    and never fall back to 'no crawler'."""
    # Case 1: compose config fails before image-rebuilt recreate
    c1 = tmp_path / "cfg_fail"
    c1.mkdir()
    ctx1 = _setup_image_deploy_env(c1, change_files={"uv.lock": "version = 1\n# bump\n"}, compose_config_fail=True)
    res1 = _run_deploy(ctx1, c1)
    assert res1.returncode != 0
    assert "docker compose config failed" in res1.stderr
    events1 = Path(ctx1["events_trace"]).read_text().splitlines()
    assert not any(e.startswith("docker:compose_up:") for e in events1)
    assert not any(e.startswith("docker:restart:") for e in events1)

    # Case 2: backend resolves to unexpected image in compose config
    c2 = tmp_path / "wrong_img"
    c2.mkdir()
    ctx2 = _setup_image_deploy_env(
        c2,
        change_files={"uv.lock": "version = 1\n# bump\n"},
        compose_config_wrong_image=True,
    )
    res2 = _run_deploy(ctx2, c2)
    assert res2.returncode != 0
    assert "compose config verification failed" in res2.stderr
    assert "wrong-image:latest" in res2.stderr
    events2 = Path(ctx2["events_trace"]).read_text().splitlines()
    assert not any(e.startswith("docker:compose_up:") for e in events2)
    assert not any(e.startswith("docker:restart:") for e in events2)

    # Case 3: regular deploy where `docker compose config --services` fails must abort (not treat as no crawler)
    c3 = tmp_path / "svcs_fail"
    c3.mkdir()
    ctx3 = _setup_image_deploy_env(c3, compose_config_services_fail=True)
    res3 = _run_deploy(ctx3, c3)
    assert res3.returncode != 0
    assert "docker compose config --services failed" in res3.stderr
    events3 = Path(ctx3["events_trace"]).read_text().splitlines()
    assert not any(e.startswith("docker:restart:") for e in events3)


def test_image_build_and_import_check_failures_keep_latest_intact_and_revert(tmp_path: Path) -> None:
    """Build or import check failure leaves :latest untouched (never promoted), reverts code
    to PRE_FF, removes pending state file, and never touches running backend/crawler."""
    # Case 1: build fails
    c1 = tmp_path / "build_fail"
    c1.mkdir()
    ctx1 = _setup_image_deploy_env(
        c1,
        change_files={"uv.lock": "version = 1\n# broken dep\n"},
        docker_build_fail=True,
    )
    res1 = _run_deploy(ctx1, c1)
    assert res1.returncode != 0
    assert "backend image build failed" in res1.stderr
    assert "image_rebuilt=0" in res1.stdout
    assert subprocess.check_output(["git", "-C", str(ctx1["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx1["v1"]
    assert not Path(ctx1["pending_state_file"]).exists()
    events1 = Path(ctx1["events_trace"]).read_text().splitlines()
    assert not any("->dalton-langalpha-backend:latest" in e for e in events1)
    assert not any(e.startswith("docker:compose_run:") for e in events1)
    assert not any(e.startswith("docker:restart:") for e in events1)
    assert not any(e.startswith("docker:compose_up:") for e in events1)

    # Case 2: import check fails on candidate tag (:latest never promoted!)
    c2 = tmp_path / "check_fail"
    c2.mkdir()
    ctx2 = _setup_image_deploy_env(
        c2,
        change_files={"pyproject.toml": '[project]\nname = "dalton"\nversion = "1.2.0"\n'},
        import_check_fail=True,
    )
    res2 = _run_deploy(ctx2, c2)
    assert res2.returncode != 0
    assert "rebuilt backend image import check failed" in res2.stderr
    assert "ModuleNotFoundError: No module named 'uvloop'" in res2.stderr
    assert subprocess.check_output(["git", "-C", str(ctx2["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx2["v1"]
    assert not Path(ctx2["pending_state_file"]).exists()
    events2 = Path(ctx2["events_trace"]).read_text().splitlines()
    assert any(e.startswith("docker:compose_run:") for e in events2)
    assert not any("->dalton-langalpha-backend:latest" in e for e in events2)
    assert not any(e.startswith("docker:restart:") for e in events2)
    assert not any(e.startswith("docker:compose_up:") for e in events2)


def test_revert_after_image_rebuild_restores_rollback_tag_and_recreates_with_same_compose(tmp_path: Path) -> None:
    """When post-recreate health fails, auto-revert re-tags rollback-<PRE_FF[:12]> -> :latest
    and force-recreates backend & crawler using the exact same explicit Compose project & files."""
    ctx = _setup_image_deploy_env(
        tmp_path,
        change_files={"uv.lock": "version = 1\n# new uvloop lock\n"},
        crawler_health_fail=True,
    )
    res = _run_deploy(ctx, tmp_path)
    assert res.returncode != 0
    assert "POST-REVERT HEALTH REPORT: all revert steps and post-revert checks passed" in res.stdout
    assert "部署记录:" in res.stdout
    assert "image_rebuilt=1" in res.stdout
    assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v1"]

    v1 = str(ctx["v1"])
    rollback_tag = f"dalton-langalpha-backend:rollback-{v1[:12]}"
    events = Path(ctx["events_trace"]).read_text().splitlines()
    idx_reset = events.index("git:reset")
    post_reset = events[idx_reset:]

    idx_restore_tag = post_reset.index(f"docker:tag:{rollback_tag}->dalton-langalpha-backend:latest")
    idx_revert_recreate = post_reset.index(
        "docker:compose_up:compose -p dalton-langalpha -f docker-compose.yml -f docker-compose.dalton.yml up -d --no-deps --no-build --force-recreate backend crawler"
    )
    assert idx_restore_tag < idx_revert_recreate, f"Unexpected post-reset order: {post_reset}"
    assert not any(e.startswith("docker:restart:") for e in post_reset)


def test_pending_state_file_at_startup_refuses_deploy_without_touching_anything(tmp_path: Path) -> None:
    """When deploy_pending_image.state exists at startup, deploy_main.sh immediately refuses to
    deploy, prints the state file contents and manual recovery steps, touches nothing, and exits non-zero."""
    ctx = _setup_image_deploy_env(tmp_path, change_files={"uv.lock": "version = 1\n# bump\n"})
    state_file = Path(ctx["pending_state_file"])
    state_file.parent.mkdir(parents=True, exist_ok=True)
    v1 = str(ctx["v1"])
    v2 = str(ctx["v2"])
    state_body = (
        f"PENDING_PRE_FF={v1}\n"
        f"PENDING_TARGET={v2}\n"
        f"PENDING_CANDIDATE_TAG=dalton-langalpha-backend:candidate-{v2[:12]}\n"
        f"PENDING_ROLLBACK_TAG=dalton-langalpha-backend:rollback-{v1[:12]}\n"
        f"PENDING_STARTED_AT=2026-11-28T10:00:00Z\n"
        f"PENDING_STAGE=building\n"
    )
    state_file.write_text(state_body, encoding="utf-8")

    res = _run_deploy(ctx, tmp_path)
    assert res.returncode != 0
    assert not _is_lock_held(Path(ctx["lock_file"]))
    # Prints state file contents and manual recovery steps
    assert f"PENDING_PRE_FF={v1}" in res.stderr
    assert f"PENDING_TARGET={v2}" in res.stderr
    assert f"dalton-langalpha-backend:candidate-{v2[:12]}" in res.stderr
    assert f"dalton-langalpha-backend:rollback-{v1[:12]}" in res.stderr
    assert "PENDING_STARTED_AT=2026-11-28T10:00:00Z" in res.stderr
    assert "git rev-parse HEAD" in res.stderr
    assert "alembic_version_dalton" in res.stderr
    assert "alembic_version" in res.stderr
    assert "alembic_version_finance" in res.stderr
    assert "docker compose -f docker-compose.yml -f docker-compose.dalton.yml up -d --no-deps --force-recreate backend crawler" in res.stderr
    assert f'rm -f "{state_file}"' in res.stderr
    # Touches nothing: HEAD unchanged, state file preserved, no git/docker/wait_backend_idle events
    assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == v1
    assert state_file.read_text(encoding="utf-8") == state_body
    assert not Path(ctx["events_trace"]).exists() or Path(ctx["events_trace"]).read_text().strip() == ""
    assert not Path(ctx["docker_trace"]).exists() or Path(ctx["docker_trace"]).read_text().strip() == ""


def test_migration_and_dependency_change_first_build_failure_and_realtime_db_check(tmp_path: Path) -> None:
    """Build failure pre-container auto-revert always checks BOTH live DB migration chains in real time:
    Case A: migration + dependency change, live DB confirmed at PRE_FF -> reverts code, deletes state file,
            and subsequent deploy succeeds.
    Case B: migration + dependency change, live DB unreadable -> preserves state file, stays at TARGET;
            next deploy refuses to run without touching anything until operator resolves & deletes state file.
    Case C: NO migration change (MIGRATING_DEPLOY=0), build fails, live DB unreadable during revert ->
            must NOT trust cached pre-deploy DB revision; blocks auto-revert and preserves state file."""
    # Case A: live DB chains confirmed at PRE_FF
    c1 = tmp_path / "db_confirmed"
    c1.mkdir()
    ctx1 = _setup_image_deploy_env(
        c1,
        change_files={"uv.lock": "version = 1\n# uvloop + migration\n"},
        with_migration_change=True,
        docker_build_fail=True,
    )
    res1_fail = _run_deploy(ctx1, c1)
    assert res1_fail.returncode != 0
    assert "pre-container image failure: both DB migration chains confirmed at PRE_FF" in res1_fail.stdout
    assert subprocess.check_output(["git", "-C", str(ctx1["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx1["v1"]
    assert not Path(ctx1["pending_state_file"]).exists()

    # Subsequent deploy after clean revert succeeds
    (Path(ctx1["flags_dir"]) / "build_fail").write_text("0")
    res1_ok = _run_deploy(ctx1, c1)
    assert res1_ok.returncode == 0, res1_ok.stdout + res1_ok.stderr
    assert "image_rebuilt=1" in res1_ok.stdout
    assert subprocess.check_output(["git", "-C", str(ctx1["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx1["v2"]
    assert not Path(ctx1["pending_state_file"]).exists()

    # Case B: live DB chains unreadable during revert -> preserves state file; next deploy refuses
    c2 = tmp_path / "db_unreadable"
    c2.mkdir()
    ctx2 = _setup_image_deploy_env(
        c2,
        change_files={"uv.lock": "version = 1\n# uvloop + migration\n"},
        with_migration_change=True,
        docker_build_fail=True,
        db_unreadable_after_pre_check=True,
    )
    res2_fail = _run_deploy(ctx2, c2)
    assert res2_fail.returncode != 0
    assert "preserving pending image state file" in res2_fail.stderr
    assert subprocess.check_output(["git", "-C", str(ctx2["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx2["v2"]
    pending_file = Path(ctx2["pending_state_file"])
    assert pending_file.is_file()
    pending_text = pending_file.read_text(encoding="utf-8")
    assert f"PENDING_PRE_FF={ctx2['v1']}" in pending_text
    assert f"PENDING_TARGET={ctx2['v2']}" in pending_text
    assert f"PENDING_CANDIDATE_TAG=dalton-langalpha-backend:candidate-{str(ctx2['v2'])[:12]}" in pending_text
    assert "PENDING_STARTED_AT=" in pending_text

    # Next deploy MUST refuse without touching anything
    Path(ctx2["events_trace"]).write_text("")
    Path(ctx2["docker_trace"]).write_text("")
    res2_refused = _run_deploy(ctx2, c2)
    assert res2_refused.returncode != 0
    assert "refusing to deploy until resolved manually" in res2_refused.stderr
    assert f"PENDING_TARGET={ctx2['v2']}" in res2_refused.stderr
    assert pending_file.is_file()
    assert Path(ctx2["events_trace"]).read_text().strip() == ""
    assert Path(ctx2["docker_trace"]).read_text().strip() == ""

    # Case C: MIGRATING_DEPLOY=0 (no migrations), build fails, live DB unreadable during revert -> blocks revert!
    c3 = tmp_path / "non_migrating_db_unreadable"
    c3.mkdir()
    ctx3 = _setup_image_deploy_env(
        c3,
        change_files={"uv.lock": "version = 1\n# dep only\n"},
        with_migration_change=False,
        docker_build_fail=True,
        db_unreadable_after_pre_check=True,
    )
    res3_fail = _run_deploy(ctx3, c3)
    assert res3_fail.returncode != 0
    assert "live DB migration versions unreadable" in res3_fail.stderr
    assert subprocess.check_output(["git", "-C", str(ctx3["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx3["v2"]
    assert Path(ctx3["pending_state_file"]).is_file()


def _run_and_interrupt_at_marker(
    ctx: dict[str, Path | str],
    case_dir: Path,
    marker: Path,
    sig: signal.Signals,
) -> subprocess.CompletedProcess[str]:
    repo = Path(ctx["repo"])
    proc = subprocess.Popen(
        ["bash", str(repo / "scripts/dalton/ops/prod/deploy_main.sh"), "--local-build"],
        env=_deploy_env_dict(ctx, case_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline and not marker.exists():
        assert proc.poll() is None, f"deploy exited early before marker {marker}: {proc.communicate()}"
        time.sleep(0.05)
    assert marker.exists(), f"marker {marker} was not reached in time"
    proc.send_signal(sig)
    out, err = proc.communicate(timeout=20)
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def test_interrupt_preserves_pending_state_and_next_deploy_refuses(tmp_path: Path) -> None:
    """Covers SIGINT / SIGTERM interrupts across all critical points:
    1) during image build (SIGTERM) -> preserves state file; next deploy refuses without touching anything
    2) during import check (SIGINT) -> stops & deletes named container, preserves state file; next deploy refuses
    3) right during candidate->:latest promotion (SIGTERM) -> deferred signal completes IMAGE_REBUILT=1,
       restores :latest from rollback tag, preserves state file; next deploy refuses
    4) after promote, before container recreate (SIGTERM) -> restores :latest, preserves state file; next deploy refuses."""
    # Point 1: SIGTERM during image build
    c1 = tmp_path / "int_build"
    c1.mkdir()
    m1 = c1 / "build.marker"
    ctx1 = _setup_image_deploy_env(
        c1,
        change_files={"uv.lock": "version = 1\n# int build\n"},
        marker_on_build=m1,
    )
    res1 = _run_and_interrupt_at_marker(ctx1, c1, m1, signal.SIGTERM)
    assert res1.returncode != 0
    assert not _is_lock_held(Path(ctx1["lock_file"]))
    assert Path(ctx1["pending_state_file"]).is_file()
    state1 = Path(ctx1["pending_state_file"]).read_text()
    assert "PENDING_STAGE=building" in state1
    assert "PENDING_STARTED_AT=" in state1
    events1 = Path(ctx1["events_trace"]).read_text().splitlines()
    assert not any("->dalton-langalpha-backend:latest" in e for e in events1)

    Path(ctx1["events_trace"]).write_text("")
    Path(ctx1["docker_trace"]).write_text("")
    refused1 = _run_deploy(ctx1, c1)
    assert refused1.returncode != 0
    assert "refusing to deploy until resolved manually" in refused1.stderr
    assert Path(ctx1["events_trace"]).read_text().strip() == ""
    assert Path(ctx1["docker_trace"]).read_text().strip() == ""

    # Point 2: SIGINT during import check -> named container stopped & deleted, state preserved
    c2 = tmp_path / "int_check"
    c2.mkdir()
    m2 = c2 / "check.marker"
    ctx2 = _setup_image_deploy_env(
        c2,
        change_files={"uv.lock": "version = 1\n# int check\n"},
        marker_on_import_check=m2,
    )
    res2 = _run_and_interrupt_at_marker(ctx2, c2, m2, signal.SIGINT)
    assert res2.returncode != 0
    assert not _is_lock_held(Path(ctx2["lock_file"]))
    assert Path(ctx2["pending_state_file"]).is_file()
    assert "PENDING_STAGE=checking" in Path(ctx2["pending_state_file"]).read_text()
    cname2 = Path(ctx2["import_container_name_file"]).read_text().strip()
    assert cname2.startswith("dalton-import-check-")
    assert not (Path(ctx2["containers_dir"]) / f"{cname2}.state").exists(), (
        f"Daemon import-check container {cname2} must be stopped and removed after SIGINT"
    )
    events2 = Path(ctx2["events_trace"]).read_text().splitlines()
    assert f"docker:stop:{cname2}" in events2
    assert f"docker:rm:{cname2}" in events2
    assert not any("->dalton-langalpha-backend:latest" in e for e in events2)

    Path(ctx2["events_trace"]).write_text("")
    refused2 = _run_deploy(ctx2, c2)
    assert refused2.returncode != 0
    assert "refusing to deploy until resolved manually" in refused2.stderr
    assert Path(ctx2["events_trace"]).read_text().strip() == ""

    # Point 3: SIGTERM right when docker tag candidate -> :latest runs (deferred signal section)
    c3 = tmp_path / "int_promote"
    c3.mkdir()
    m3 = c3 / "promote.marker"
    ctx3 = _setup_image_deploy_env(
        c3,
        change_files={"uv.lock": "version = 1\n# int promote\n"},
        marker_on_promote_tag=m3,
    )
    res3 = _run_and_interrupt_at_marker(ctx3, c3, m3, signal.SIGTERM)
    assert res3.returncode != 0
    assert not _is_lock_held(Path(ctx3["lock_file"]))
    assert Path(ctx3["pending_state_file"]).is_file()
    events3 = Path(ctx3["events_trace"]).read_text().splitlines()
    rb3 = f"dalton-langalpha-backend:rollback-{str(ctx3['v1'])[:12]}"
    assert f"docker:tag:{rb3}->dalton-langalpha-backend:latest" in events3, (
        f"Deferred signal handler must restore :latest from rollback tag: {events3}"
    )
    assert not any(e.startswith("docker:compose_up:") for e in events3)

    # Point 4: SIGTERM after promote, before container recreate (during frontend build)
    c4 = tmp_path / "int_pre_recreate"
    c4.mkdir()
    m4 = c4 / "fe.marker"
    ctx4 = _setup_image_deploy_env(
        c4,
        change_files={"uv.lock": "version = 1\n# int pre recreate\n"},
        marker_on_frontend_build=m4,
    )
    res4 = _run_and_interrupt_at_marker(ctx4, c4, m4, signal.SIGTERM)
    assert res4.returncode != 0
    assert not _is_lock_held(Path(ctx4["lock_file"]))
    assert Path(ctx4["pending_state_file"]).is_file()
    events4 = Path(ctx4["events_trace"]).read_text().splitlines()
    rb4 = f"dalton-langalpha-backend:rollback-{str(ctx4['v1'])[:12]}"
    assert f"docker:tag:{rb4}->dalton-langalpha-backend:latest" in events4
    assert not any(e.startswith("docker:compose_up:") for e in events4)

    Path(ctx4["events_trace"]).write_text("")
    refused4 = _run_deploy(ctx4, c4)
    assert refused4.returncode != 0
    assert "refusing to deploy until resolved manually" in refused4.stderr
    assert Path(ctx4["events_trace"]).read_text().strip() == ""


def test_compose_config_json_stdin_never_leaks_secret_in_argv_xtrace_or_diagnostics(
    tmp_path: Path,
) -> None:
    """_verify_backend_crawler_compose_config pipes `docker compose config --format json` over
    stdin to Python, extracts only project/service/image fields, and never exposes test credentials
    in Python argv, bash -x xtrace output, or failure diagnostics."""
    for case_name, wrong_img, cfg_fail in (
        ("ok", False, False),
        ("mismatch", True, False),
        ("compose_error", False, True),
    ):
        case_dir = tmp_path / case_name
        case_dir.mkdir()
        argv_log = case_dir / "python_argv.log"
        ctx = _setup_image_deploy_env(
            case_dir,
            compose_config_wrong_image=wrong_img,
            compose_config_fail=cfg_fail,
            record_python_argv=argv_log,
        )
        env = _deploy_env_dict(ctx, case_dir, extra_env={"DALTON_DEPLOY_LIB_ONLY": "1"})
        res = subprocess.run(
            [
                "bash",
                "-x",
                "-euo",
                "pipefail",
                "-c",
                f'cd "{ctx["repo"]}" && source "{_DEPLOY_SCRIPT}" && _verify_backend_crawler_compose_config "dalton-langalpha-backend:latest"',
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if not wrong_img and not cfg_fail:
            assert res.returncode == 0, res.stdout + res.stderr
        else:
            assert res.returncode != 0
        combined_output = res.stdout + "\n" + res.stderr
        assert _TEST_COMPOSE_SECRET not in combined_output, (
            f"Secret leaked into bash -x or diagnostics ({case_name}):\n{combined_output}"
        )
        assert argv_log.is_file()
        argv_text = argv_log.read_text(encoding="utf-8")
        assert _TEST_COMPOSE_SECRET not in argv_text, (
            f"Secret leaked into Python process argv ({case_name}):\n{argv_text}"
        )
        if wrong_img:
            assert "project=dalton-langalpha" in res.stderr
            assert "wrong-image:latest" in res.stderr
            assert "dalton-langalpha-backend:latest" in res.stderr


def test_non_image_recreate_revert_rechecks_old_compose_and_stops_on_failure(tmp_path: Path) -> None:
    """When --recreate runs without an image rebuild and a post-recreate step fails, revert resets
    to PRE_FF and re-runs Compose image verification on the old commit BEFORE touching containers.
    If old Compose config fails or resolves to an unexpected image, revert skips container recreate
    and records compose_config_revert in failed steps."""
    for case_name, fail_revert, wrong_revert in (
        ("old_compose_parse_fail", True, False),
        ("old_compose_wrong_image", False, True),
    ):
        cdir = tmp_path / case_name
        cdir.mkdir()
        ctx = _setup_image_deploy_env(
            cdir,
            change_files={"web/src/App.tsx": "export function App() { return 2; }\n"},
            crawler_health_fail=True,
            compose_config_fail_on_revert=fail_revert,
            compose_config_wrong_image_on_revert=wrong_revert,
        )
        res = _run_deploy(ctx, cdir, args=["--recreate"])
        assert res.returncode != 0
        assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v1"]
        assert "POST-REVERT REPORT: FAILED" in res.stdout
        assert "compose_config_revert" in res.stdout
        assert "compose config verification failed on reverted commit before --recreate" in res.stderr

        events = Path(ctx["events_trace"]).read_text().splitlines()
        idx_reset = events.index("git:reset")
        pre_reset = events[:idx_reset]
        post_reset = events[idx_reset:]
        # Forward recreate happened before reset, but NO backend/crawler compose up after reset!
        assert any(e.startswith("docker:compose_up:") for e in pre_reset), pre_reset
        assert not any(e.startswith("docker:compose_up:") for e in post_reset), (
            f"Revert must NOT touch containers when old Compose verification fails: {post_reset}"
        )
        assert not any(e.startswith("docker:restart:") for e in post_reset), post_reset


def test_import_check_named_container_stopped_and_removed_on_timeout(tmp_path: Path) -> None:
    """When candidate image import check times out, deploy kills the host-side compose client PGID
    AND explicitly stops & removes the named daemon container (dalton-import-check-<pid>)."""
    ctx = _setup_image_deploy_env(
        tmp_path,
        change_files={"uv.lock": "version = 1\n# hung import check\n"},
        hang_on_import_check=True,
    )
    res = _run_deploy(
        ctx,
        tmp_path,
        extra_env={"DALTON_BACKEND_IMAGE_IMPORT_CHECK_TIMEOUT": "2"},
    )
    assert res.returncode != 0
    assert "rebuilt backend image import check timed out after 2s" in res.stderr
    assert not _is_lock_held(Path(ctx["lock_file"]))
    assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v1"]
    assert not Path(ctx["pending_state_file"]).exists()

    cname = Path(ctx["import_container_name_file"]).read_text().strip()
    assert cname.startswith("dalton-import-check-")
    assert not (Path(ctx["containers_dir"]) / f"{cname}.state").exists(), (
        f"Daemon import-check container {cname} still running/present after timeout"
    )
    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert f"docker:stop:{cname}" in events
    assert f"docker:rm:{cname}" in events
    assert not any("->dalton-langalpha-backend:latest" in e for e in events)
    assert not any(e.startswith("docker:compose_up:") for e in events)


def test_stuck_image_build_times_out_kills_pgid_and_releases_lock(tmp_path: Path) -> None:
    """A stuck backend image build hits DALTON_BACKEND_IMAGE_BUILD_TIMEOUT, kills the entire
    process group (including descendant processes), leaves :latest untouched, reverts code,
    removes pending state file when live DB matches PRE_FF, and releases the deploy lock."""
    ctx = _setup_image_deploy_env(
        tmp_path,
        change_files={"uv.lock": "version = 1\n# hung build\n"},
        hang_on_build=True,
    )
    res = _run_deploy(
        ctx,
        tmp_path,
        extra_env={"DALTON_BACKEND_IMAGE_BUILD_TIMEOUT": "2"},
    )
    assert res.returncode != 0
    assert "backend image build timed out after 2s" in res.stderr
    assert not _is_lock_held(Path(ctx["lock_file"]))
    assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v1"]
    assert not Path(ctx["pending_state_file"]).exists()

    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert not any("->dalton-langalpha-backend:latest" in e for e in events)
    assert not any(e.startswith("docker:compose_up:") for e in events)

    child_pid_file = Path(ctx["build_child_pid_file"])
    if child_pid_file.is_file():
        child_pid = int(child_pid_file.read_text().strip())
        # Wait briefly for OS reaping, then confirm descendant process was terminated
        alive = True
        for _ in range(20):
            try:
                os.kill(child_pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                alive = False
                break
        assert not alive, f"Hung build descendant PID {child_pid} still alive after timeout"


def test_promoting_write_failure_preserves_state_file_and_exits_nonzero(tmp_path: Path) -> None:
    """When writing PENDING_STAGE=promoting fails after import check passes, deploy preserves
    the existing pending image state file, does not touch :latest, exits non-zero, and the next
    deploy refuses until resolved manually."""
    ctx = _setup_image_deploy_env(
        tmp_path,
        change_files={"uv.lock": "version = 1\n# promoting write fail\n"},
        make_state_dir_readonly_after_import_check=True,
    )
    locks_dir = Path(ctx["lock_file"]).parent
    try:
        res = _run_deploy(ctx, tmp_path)
    finally:
        if locks_dir.exists():
            locks_dir.chmod(0o755)

    assert res.returncode != 0
    assert "failed to update pending backend image state file to promoting" in res.stderr
    assert "preserving pending image state file" in res.stderr
    assert not _is_lock_held(Path(ctx["lock_file"]))
    state_file = Path(ctx["pending_state_file"])
    assert state_file.is_file(), "Pending image state file MUST be preserved when promoting write fails"
    assert "PENDING_STAGE=checking" in state_file.read_text(encoding="utf-8")
    # HEAD stays at TARGET (auto-revert blocked after entering promoting)
    assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v2"]
    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert not any("->dalton-langalpha-backend:latest" in e for e in events)
    assert not any(e.startswith("docker:compose_up:") for e in events)

    # Next deploy refuses without touching anything
    Path(ctx["events_trace"]).write_text("")
    Path(ctx["docker_trace"]).write_text("")
    refused = _run_deploy(ctx, tmp_path)
    assert refused.returncode != 0
    assert "refusing to deploy until resolved manually" in refused.stderr
    assert Path(ctx["events_trace"]).read_text().strip() == ""
    assert Path(ctx["docker_trace"]).read_text().strip() == ""


def test_promote_tag_error_and_drifted_latest_preserve_state_file(tmp_path: Path) -> None:
    """Covers three safety boundaries around :latest promotion:
    1) docker tag candidate -> :latest mutates :latest on daemon then returns error -> preserves
       state file, reports actual :latest ID vs pre-build ID, exits non-zero, refuses next deploy.
    2) docker tag candidate -> :latest fails without mutating :latest -> still preserves state
       file because promoting stage was already entered, exits non-zero.
    3) build fails pre-promoting, but :latest image ID no longer matches pre-build ID -> revert
       must NOT delete state file."""
    # Case 1: daemon mutated :latest then returned error
    c1 = tmp_path / "tag_mutated_then_err"
    c1.mkdir()
    ctx1 = _setup_image_deploy_env(
        c1,
        change_files={"uv.lock": "version = 1\n# tag err after mutate\n"},
        promote_tag_mutates_latest_before_error=True,
    )
    res1 = _run_deploy(ctx1, c1)
    assert res1.returncode != 0
    assert not _is_lock_held(Path(ctx1["lock_file"]))
    assert "failed to promote" in res1.stderr
    assert f"actual_latest_id=sha256:cand-candidate-{str(ctx1['v2'])[:12]}" in res1.stderr
    assert "pre_build_id=sha256:prebuild0001" in res1.stderr
    assert Path(ctx1["pending_state_file"]).is_file()
    assert "PENDING_STAGE=promoting" in Path(ctx1["pending_state_file"]).read_text(encoding="utf-8")
    assert subprocess.check_output(["git", "-C", str(ctx1["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx1["v2"]

    Path(ctx1["events_trace"]).write_text("")
    refused1 = _run_deploy(ctx1, c1)
    assert refused1.returncode != 0
    assert "refusing to deploy until resolved manually" in refused1.stderr
    assert Path(ctx1["events_trace"]).read_text().strip() == ""

    # Case 2: docker tag returns error without changing :latest
    c2 = tmp_path / "tag_err_unchanged"
    c2.mkdir()
    ctx2 = _setup_image_deploy_env(
        c2,
        change_files={"uv.lock": "version = 1\n# tag err unchanged\n"},
        promote_tag_fail=True,
    )
    res2 = _run_deploy(ctx2, c2)
    assert res2.returncode != 0
    assert not _is_lock_held(Path(ctx2["lock_file"]))
    assert "failed to promote" in res2.stderr
    assert "actual_latest_id=sha256:prebuild0001" in res2.stderr
    assert Path(ctx2["pending_state_file"]).is_file()
    assert "PENDING_STAGE=promoting" in Path(ctx2["pending_state_file"]).read_text(encoding="utf-8")

    # Case 3: build fails pre-promoting, but :latest drifted externally -> must NOT clear state
    c3 = tmp_path / "build_fail_drifted_latest"
    c3.mkdir()
    ctx3 = _setup_image_deploy_env(
        c3,
        change_files={"uv.lock": "version = 1\n# build fail drifted latest\n"},
        docker_build_fail=True,
        mutate_latest_id_on_build_fail=True,
    )
    res3 = _run_deploy(ctx3, c3)
    assert res3.returncode != 0
    assert "does not match pre-build ID" in res3.stderr
    assert Path(ctx3["pending_state_file"]).is_file()
    assert subprocess.check_output(["git", "-C", str(ctx3["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx3["v2"]


def test_import_check_cleanup_unconfirmed_on_daemon_or_rm_failure_preserves_state_and_container(
    tmp_path: Path,
) -> None:
    """Import check container cleanup succeeds ONLY when Docker daemon responds and confirms the
    container no longer exists:
    Case 1 (daemon query failure): docker inspect cannot reach daemon after import check timeout ->
            preserves pending image state file and container name, exits non-zero.
    Case 2 (rm failure): docker rm fails and container remains present after import check failure ->
            preserves pending image state file and container name, exits non-zero."""
    # Case 1: daemon query failure on timeout
    c1 = tmp_path / "daemon_query_fail"
    c1.mkdir()
    ctx1 = _setup_image_deploy_env(
        c1,
        change_files={"uv.lock": "version = 1\n# daemon fail\n"},
        hang_on_import_check=True,
        import_check_inspect_daemon_fail=True,
    )
    res1 = _run_deploy(
        ctx1,
        c1,
        extra_env={"DALTON_BACKEND_IMAGE_IMPORT_CHECK_TIMEOUT": "2"},
    )
    assert res1.returncode != 0
    assert not _is_lock_held(Path(ctx1["lock_file"]))
    cname1 = Path(ctx1["import_container_name_file"]).read_text().strip()
    assert cname1.startswith("dalton-import-check-")
    assert "cannot confirm cleanup of import check container" in res1.stderr
    assert cname1 in res1.stderr
    state1_file = Path(ctx1["pending_state_file"])
    assert state1_file.is_file()
    state1_text = state1_file.read_text(encoding="utf-8")
    assert "PENDING_STAGE=import_check_cleanup_unconfirmed" in state1_text
    assert f"PENDING_IMPORT_CHECK_CONTAINER={cname1}" in state1_text
    assert subprocess.check_output(["git", "-C", str(ctx1["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx1["v2"]

    refused1 = _run_deploy(ctx1, c1)
    assert refused1.returncode != 0
    assert cname1 in refused1.stderr

    # Case 2: docker rm fails so container remains present
    c2 = tmp_path / "rm_fail"
    c2.mkdir()
    ctx2 = _setup_image_deploy_env(
        c2,
        change_files={"uv.lock": "version = 1\n# rm fail\n"},
        import_check_fail=True,
        import_check_rm_fail=True,
    )
    res2 = _run_deploy(ctx2, c2)
    assert res2.returncode != 0
    assert not _is_lock_held(Path(ctx2["lock_file"]))
    cname2 = Path(ctx2["import_container_name_file"]).read_text().strip()
    assert cname2.startswith("dalton-import-check-")
    assert "still present after stop/kill/rm cleanup attempts" in res2.stderr
    assert cname2 in res2.stderr
    state2_file = Path(ctx2["pending_state_file"])
    assert state2_file.is_file()
    state2_text = state2_file.read_text(encoding="utf-8")
    assert "PENDING_STAGE=import_check_cleanup_unconfirmed" in state2_text
    assert f"PENDING_IMPORT_CHECK_CONTAINER={cname2}" in state2_text
    assert subprocess.check_output(["git", "-C", str(ctx2["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx2["v2"]


def test_success_path_state_file_removal_failure_reports_published_and_exits_nonzero(
    tmp_path: Path,
) -> None:
    """When all services and checks pass on an image-rebuilt deploy, but removing
    deploy_pending_image.state fails, deploy explicitly reports '服务已发布、状态清理未完成',
    releases the deploy lock, and exits non-zero."""
    ctx = _setup_image_deploy_env(
        tmp_path,
        change_files={"uv.lock": "version = 1\n# cleanup fail on success\n"},
        make_state_dir_readonly_before_cleanup=True,
    )
    locks_dir = Path(ctx["lock_file"]).parent
    try:
        res = _run_deploy(ctx, tmp_path)
    finally:
        if locks_dir.exists():
            locks_dir.chmod(0o755)

    assert res.returncode != 0
    assert "服务已发布、状态清理未完成" in res.stderr
    assert "failed to remove pending backend image state file" in res.stderr
    assert "部署记录:" in res.stdout
    assert "image_rebuilt=1" in res.stdout
    assert not _is_lock_held(Path(ctx["lock_file"]))
    assert Path(ctx["pending_state_file"]).is_file()


def test_predeploy_prod_dotenv_validation_rejects_invalid_env_without_values_or_side_effects(
    tmp_path: Path,
) -> None:
    """Before touching git, backups, wait_backend_idle, or Docker, deploy_main.sh validates
    production .env with Python dotenv rules (never sourcing it):
    Case 1: unclosed quote on line 3 -> exits non-zero, reports line 3, never leaks secret value,
            touches nothing, releases lock.
    Case 2: bare stray line without '=' on line 2 -> exits non-zero, reports line 2, never leaks
            the stray token, touches nothing.
    Case 3: shell command substitution inside malformed .env is NEVER executed (proving no `source`).
    Case 4: valid complex dotenv (comments, export, empty value, multiline quoted, ${VAR}) passes."""
    # Case 1: unclosed quote containing a secret on line 3
    c1 = tmp_path / "unclosed_quote"
    c1.mkdir()
    secret1 = "super-secret-dotenv-unclosed-884422"
    ctx1 = _setup_image_deploy_env(
        c1,
        repo_env_content=(
            "DALTON_HOST_PLATFORM=macos\n"
            "# comment line\n"
            f'API_SECRET="{secret1}\n'
        ),
    )
    res1 = _run_deploy(ctx1, c1)
    assert res1.returncode != 0
    assert "line 3" in res1.stderr
    assert secret1 not in res1.stdout and secret1 not in res1.stderr
    assert not _is_lock_held(Path(ctx1["lock_file"]))
    assert not Path(ctx1["events_trace"]).exists() or Path(ctx1["events_trace"]).read_text().strip() == ""
    assert not Path(ctx1["docker_trace"]).exists() or Path(ctx1["docker_trace"]).read_text().strip() == ""

    # Case 2: bare line without '=' on line 2
    c2 = tmp_path / "missing_equals"
    c2.mkdir()
    secret2 = "STRAY_SECRET_TOKEN_773311"
    ctx2 = _setup_image_deploy_env(
        c2,
        repo_env_content=(
            "DALTON_HOST_PLATFORM=macos\n"
            f"{secret2}\n"
        ),
    )
    res2 = _run_deploy(ctx2, c2)
    assert res2.returncode != 0
    assert "line 2" in res2.stderr
    assert secret2 not in res2.stdout and secret2 not in res2.stderr
    assert not _is_lock_held(Path(ctx2["lock_file"]))
    assert not Path(ctx2["events_trace"]).exists() or Path(ctx2["events_trace"]).read_text().strip() == ""
    assert not Path(ctx2["docker_trace"]).exists() or Path(ctx2["docker_trace"]).read_text().strip() == ""

    # Case 3: shell command substitution MUST NOT be executed (no `source`)
    c3 = tmp_path / "no_source_exec"
    c3.mkdir()
    side_effect = c3 / "must_not_be_created"
    secret3 = "trailing-secret-662200"
    ctx3 = _setup_image_deploy_env(
        c3,
        repo_env_content=(
            f'DALTON_HOST_PLATFORM=macos\n'
            f'CMD_TEST=$(touch "{side_effect}")\n'
            f'BAD_QUOTE="abc" {secret3}\n'
        ),
    )
    res3 = _run_deploy(ctx3, c3)
    assert res3.returncode != 0
    assert "line 3" in res3.stderr
    assert secret3 not in res3.stdout and secret3 not in res3.stderr
    assert not side_effect.exists(), ".env must NEVER be sourced or executed by shell"

    # Case 4: valid complex .env passes full deploy
    c4 = tmp_path / "valid_complex"
    c4.mkdir()
    ctx4 = _setup_image_deploy_env(
        c4,
        repo_env_content=(
            "# valid production dotenv\n"
            "\n"
            "export DALTON_HOST_PLATFORM=\"macos\"\n"
            "EMPTY_KEY=\n"
            "MULTI=\"line1\n"
            "line2\"\n"
            f"INTERNAL_SERVICE_TOKEN={_TEST_COMPOSE_SECRET}\n"
            "REF_VAL=${DALTON_HOST_PLATFORM}\n"
        ),
    )
    res4 = _run_deploy(ctx4, c4)
    assert res4.returncode == 0, res4.stdout + res4.stderr
    assert "部署记录:" in res4.stdout
