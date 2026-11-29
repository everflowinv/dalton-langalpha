"""Unit tests for deploy_main.sh automatic backend Docker image rebuild on dependency changes:
- skips image rebuild when pyproject.toml / uv.lock / Dockerfile.dalton / build inputs are unchanged
- tags dalton-langalpha-backend:rollback-<PRE_FF[:12]>, runs docker_build_backend.sh --build-only
  sequentially (before frontend build), verifies imports inside the new image, and force-recreates
  backend & crawler containers when dependencies or Dockerfile inputs change
- reverts code without touching running backend/crawler when image build fails
- restores :latest from rollback tag and reverts code without touching running backend/crawler
  when post-build image import check fails
- on post-restart revert after image rebuild, re-tags rollback image to :latest and force-recreates
  backend & crawler containers
- records image_rebuilt=0 / image_rebuilt=1 in 部署记录
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEPLOY_SCRIPT = _REPO_ROOT / "scripts/dalton/ops/prod/deploy_main.sh"
_DOCKER_BUILD_SCRIPT = _REPO_ROOT / "scripts/dalton/docker_build_backend.sh"


def _setup_image_deploy_env(
    tmp_path: Path,
    *,
    change_files: dict[str, str] | None = None,
    docker_build_fail: bool = False,
    import_check_fail: bool = False,
    crawler_health_fail: bool = False,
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
    (seed / "web").mkdir(parents=True)
    (seed / "web/.keep").write_text("")
    (seed / "deploy/dalton").mkdir(parents=True)
    (seed / "deploy/dalton/Caddyfile").write_text(
        ':8088 {\n  handle /__edge_health {\n    respond "dalton-edge-ok releases-v1" 200\n  }\n}\n'
    )
    (seed / "docker-compose.yml").write_text("services:\n  backend:\n    image: dalton-langalpha-backend\n")
    (seed / "docker-compose.dalton.yml").write_text(
        "services:\n  edge:\n    volumes:\n      - ./web/releases:/srv-releases:ro\n"
    )
    (seed / "pyproject.toml").write_text('[project]\nname = "dalton"\nversion = "1.0.0"\n')
    (seed / "uv.lock").write_text("version = 1\n")
    (seed / "scripts/dalton/Dockerfile.dalton").write_text("FROM python:3.13-slim\n")
    (seed / "app.py").write_text("v1\n")

    events_trace = tmp_path / "events.trace"
    docker_trace = tmp_path / "docker.trace"

    shutil.copy2(_DEPLOY_SCRIPT, seed / "scripts/dalton/ops/prod/deploy_main.sh")
    shutil.copy2(_DOCKER_BUILD_SCRIPT, seed / "scripts/dalton/docker_build_backend.sh")
    shutil.copy2(
        _REPO_ROOT / "scripts/dalton/ops/prod/backend_busy_threads.sql",
        seed / "scripts/dalton/ops/prod/backend_busy_threads.sql",
    )
    (seed / "scripts/dalton/ops/prod/wait_backend_idle.sh").write_text("#!/bin/bash\nexit 0\n")
    (seed / "scripts/dalton/ops/prod/wait_backend_idle.sh").chmod(0o755)
    (seed / "scripts/dalton/researchdata_bridge.py").write_text(
        "import sys\nif '--self-test' in sys.argv:\n    print('researchdata-bridge self-test ok')\n    sys.exit(0)\n"
    )
    (seed / "scripts/dalton/build_frontend_prod.sh").write_text(
        f"""#!/bin/bash
set -euo pipefail
echo "frontend_build:start" >> "{events_trace}"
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
    (seed / "scripts/dalton/check_public_edge.sh").write_text("#!/bin/bash\necho 'edge ok'\nexit 0\n")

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
    (repo / ".venv/bin/python").symlink_to(sys.executable)
    (repo / ".env").write_text("DALTON_HOST_PLATFORM=macos\n", encoding="utf-8")

    # Push v2
    (seed / "app.py").write_text("v2\n")
    for rel_path, content in (change_files or {}).items():
        target = seed / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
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

    crawler_check_count = tmp_path / "crawler_check.count"
    crawler_check_count.write_text("0")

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
  tag)
    echo "docker:tag:${{2:-}}->${{3:-}}" >> "{events_trace}"
    exit 0
    ;;
  run)
    echo "docker:run:$*" >> "{events_trace}"
    if [ "{1 if import_check_fail else 0}" = "1" ]; then
      echo "ModuleNotFoundError: No module named 'uvloop'" >&2
      exit 1
    fi
    exit 0
    ;;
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
    if [[ "$*" == *" build backend"* ]]; then
      echo "docker:compose_build:sha=${{BUILD_GIT_SHA:-}}:dirty=${{BUILD_GIT_DIRTY:-}}" >> "{events_trace}"
      if [ "{1 if docker_build_fail else 0}" = "1" ]; then
        echo "ERROR: failed to solve: wheel build error" >&2
        exit 1
      fi
      echo "Successfully built dalton-langalpha-backend:latest"
      exit 0
    elif [ "${{2:-}}" = "config" ] && [ "${{3:-}}" = "--services" ]; then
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
    (fake_bin / "python3").symlink_to(sys.executable)

    return {
        "repo": repo,
        "v1": v1,
        "v2": v2,
        "fake_bin": fake_bin,
        "backup_log": backup_log,
        "lock_file": tmp_path / "locks/deploy_main.lock",
        "events_trace": events_trace,
        "docker_trace": docker_trace,
    }


def _run_deploy(ctx: dict[str, Path | str], tmp_path: Path) -> subprocess.CompletedProcess[str]:
    repo = Path(ctx["repo"])
    env = {
        "PATH": f"{ctx['fake_bin']}:/bin:/usr/bin",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "DALTON_REPO_ROOT": str(repo),
        "DALTON_PG_BACKUP_LOG": str(ctx["backup_log"]),
        "DALTON_DEPLOY_LOCK_FILE": str(ctx["lock_file"]),
        "DALTON_ALEMBIC_QUERY_RETRY_DELAY_S": "0",
    }
    cmd = ["bash", str(repo / "scripts/dalton/ops/prod/deploy_main.sh")]
    return subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)


def test_no_image_rebuild_when_dependencies_unchanged(tmp_path: Path) -> None:
    """When pyproject.toml, uv.lock, Dockerfile.dalton, and build inputs do not change,
    deploy follows the original fast path: no docker tag/build/run, uses docker restart,
    and records image_rebuilt=0 in 部署记录."""
    ctx = _setup_image_deploy_env(tmp_path)
    res = _run_deploy(ctx, tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "部署记录:" in res.stdout
    assert "image_rebuilt=0" in res.stdout

    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert not any(e.startswith("docker:tag:") for e in events)
    assert not any(e.startswith("docker:compose_build:") for e in events)
    assert not any(e.startswith("docker:run:") for e in events)
    assert any(e.startswith("docker:restart:restart dalton-langalpha-backend-1") for e in events)
    assert any(e.startswith("docker:restart:restart dalton-langalpha-crawler-1") for e in events)


def test_image_rebuilt_when_dependencies_change_tags_builds_checks_and_recreates(tmp_path: Path) -> None:
    """When dependencies or Dockerfile inputs change:
    1) tags dalton-langalpha-backend:latest -> dalton-langalpha-backend:rollback-<PRE_FF[:12]>
    2) runs docker_build_backend.sh --build-only sequentially (with BUILD_GIT_SHA injected)
       BEFORE frontend build starts (no parallel heavy builds)
    3) runs import check inside the new image (uvloop, src.dalton.crawl_service, src.server.app)
    4) force-recreates backend and crawler via compose up -d --no-deps --force-recreate backend crawler
    5) records image_rebuilt=1 in 部署记录."""
    for idx, changed in enumerate(
        (
            {"pyproject.toml": '[project]\nname = "dalton"\nversion = "1.1.0"\ndependencies = ["uvloop"]\n'},
            {"uv.lock": "version = 1\n# uvloop added\n"},
            {"scripts/dalton/Dockerfile.dalton": "FROM python:3.13-slim\nRUN true\n"},
            {"libs/chartkit/pyproject.toml": '[project]\nname = "chartkit"\nversion = "0.2.0"\n'},
        )
    ):
        case_dir = tmp_path / f"case_{idx}"
        case_dir.mkdir()
        ctx = _setup_image_deploy_env(case_dir, change_files=changed)
        res = _run_deploy(ctx, case_dir)
        assert res.returncode == 0, res.stdout + res.stderr
        assert "部署记录:" in res.stdout
        assert "image_rebuilt=1" in res.stdout

        v1 = str(ctx["v1"])
        v2 = str(ctx["v2"])
        rollback_tag = f"dalton-langalpha-backend:rollback-{v1[:12]}"
        events = Path(ctx["events_trace"]).read_text().splitlines()

        idx_tag = events.index(f"docker:tag:dalton-langalpha-backend:latest->{rollback_tag}")
        idx_build = next(
            i for i, e in enumerate(events) if e.startswith(f"docker:compose_build:sha={v2[:8]}:")
        )
        idx_run = next(
            i
            for i, e in enumerate(events)
            if e.startswith("docker:run:run --rm --entrypoint  dalton-langalpha-backend:latest /app/.venv/bin/python -B -c ")
            and "uvloop" in e
            and "src.dalton.crawl_service" in e
            and "src.server.app" in e
        )
        idx_fe_start = events.index("frontend_build:start")
        idx_recreate = events.index(
            "docker:compose_up:compose up -d --no-deps --force-recreate backend crawler"
        )

        assert idx_tag < idx_build < idx_run < idx_fe_start < idx_recreate, f"Unexpected order: {events}"
        assert not any(e.startswith("docker:restart:") for e in events)


def test_image_build_failure_reverts_without_restarting_backend(tmp_path: Path) -> None:
    """When docker_build_backend.sh --build-only fails, deploy reverts code to PRE_FF
    and never restarts or recreates backend or crawler."""
    ctx = _setup_image_deploy_env(
        tmp_path,
        change_files={"uv.lock": "version = 1\n# broken dep\n"},
        docker_build_fail=True,
    )
    res = _run_deploy(ctx, tmp_path)
    assert res.returncode != 0
    assert "backend image build failed" in res.stderr
    assert "image_rebuilt=0" in res.stdout
    assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v1"]

    v1 = str(ctx["v1"])
    rollback_tag = f"dalton-langalpha-backend:rollback-{v1[:12]}"
    events = Path(ctx["events_trace"]).read_text().splitlines()
    assert f"docker:tag:dalton-langalpha-backend:latest->{rollback_tag}" in events
    assert any(e.startswith("docker:compose_build:") for e in events)
    assert not any(e.startswith("docker:run:") for e in events)
    assert not any(e.startswith("docker:restart:") for e in events)
    assert not any(e.startswith("docker:compose_up:") for e in events)


def test_image_import_check_failure_restores_tag_and_reverts_without_restarting_backend(tmp_path: Path) -> None:
    """When post-build import check inside the new image fails, deploy restores :latest from
    the rollback tag, reverts code to PRE_FF, and never touches running backend/crawler."""
    ctx = _setup_image_deploy_env(
        tmp_path,
        change_files={"pyproject.toml": '[project]\nname = "dalton"\nversion = "1.2.0"\n'},
        import_check_fail=True,
    )
    res = _run_deploy(ctx, tmp_path)
    assert res.returncode != 0
    assert "rebuilt backend image import check failed" in res.stderr
    assert "ModuleNotFoundError: No module named 'uvloop'" in res.stderr
    assert subprocess.check_output(["git", "-C", str(ctx["repo"]), "rev-parse", "HEAD"], text=True).strip() == ctx["v1"]

    v1 = str(ctx["v1"])
    rollback_tag = f"dalton-langalpha-backend:rollback-{v1[:12]}"
    events = Path(ctx["events_trace"]).read_text().splitlines()
    idx_tag_save = events.index(f"docker:tag:dalton-langalpha-backend:latest->{rollback_tag}")
    idx_run = next(i for i, e in enumerate(events) if e.startswith("docker:run:"))
    idx_tag_restore = events.index(f"docker:tag:{rollback_tag}->dalton-langalpha-backend:latest")
    idx_reset = events.index("git:reset")
    assert idx_tag_save < idx_run < idx_tag_restore < idx_reset
    assert not any(e.startswith("docker:restart:") for e in events)
    assert not any(e.startswith("docker:compose_up:") for e in events)


def test_revert_after_image_rebuild_restores_rollback_tag_and_recreates_containers(tmp_path: Path) -> None:
    """When a deploy that rebuilt the image fails later (e.g. crawler health check fails),
    auto-revert resets code to PRE_FF, re-tags rollback-<PRE_FF[:12]> back to :latest,
    force-recreates backend & crawler containers, and records image_rebuilt=1 in 部署记录."""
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
        "docker:compose_up:compose up -d --no-deps --force-recreate backend crawler"
    )
    assert idx_restore_tag < idx_revert_recreate, f"Unexpected post-reset order: {post_reset}"
    assert not any(e.startswith("docker:restart:") for e in post_reset)
