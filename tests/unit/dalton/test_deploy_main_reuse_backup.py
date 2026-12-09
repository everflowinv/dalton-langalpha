"""Tests for pinned deploy target, DB-based migration detection, and --reuse-backup-minutes."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEPLOY_SCRIPT = _REPO_ROOT / "scripts/dalton/ops/prod/deploy_main.sh"


def _run(body: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    script = f"""
set -uo pipefail
DALTON_DEPLOY_LIB_ONLY=1
source "{_DEPLOY_SCRIPT}"
{body}
"""
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False, cwd=cwd)


def _epoch(ts: str) -> int:
    out = subprocess.run(
        ["bash", "-c", f"date -j -f '%Y-%m-%d %H:%M:%S' '{ts}' +%s 2>/dev/null || date -d '{ts}' +%s"],
        capture_output=True, text=True, check=True,
    )
    return int(out.stdout.strip())


def _setup_deploy_env(tmp_path: Path) -> dict[str, Path | str]:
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
    (seed / "scripts/dalton").mkdir(parents=True)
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

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    backup_log = tmp_path / "pg-backup.log"
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    backup_log.write_text(f"{now_str} ok  16G /backups/recent.dump\n")
    basebackup_dir = tmp_path / "pg-base"
    recent_full_id = "full-20261201-090000Z-weekly"
    recent_full_dir = basebackup_dir / recent_full_id
    recent_phys_id = "incr-20261202-090000Z-scheduled"
    recent_phys_dir = basebackup_dir / recent_phys_id
    recent_meta_dir = basebackup_dir / "meta"
    recent_full_dir.mkdir(parents=True, exist_ok=True)
    recent_phys_dir.mkdir(parents=True, exist_ok=True)
    recent_meta_dir.mkdir(parents=True, exist_ok=True)
    recent_full_manifest = b'{"PostgreSQL-Backup-Manifest-Version":2,"backup_id":"full-20261201-090000Z-weekly"}\n'
    (recent_full_dir / "backup_manifest").write_bytes(recent_full_manifest)
    (recent_meta_dir / f"{recent_full_id}.json").write_text(
        json.dumps(
            {
                "backup_id": recent_full_id,
                "kind": "full",
                "tag": "weekly",
                "chain_full_id": recent_full_id,
                "parent_id": None,
                "verified": True,
                "manifest_sha256": hashlib.sha256(recent_full_manifest).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    recent_manifest = b'{"PostgreSQL-Backup-Manifest-Version":2,"backup_id":"incr-20261202-090000Z-scheduled"}\n'
    (recent_phys_dir / "backup_manifest").write_bytes(recent_manifest)
    (recent_meta_dir / f"{recent_phys_id}.json").write_text(
        json.dumps(
            {
                "backup_id": recent_phys_id,
                "kind": "incremental",
                "tag": "scheduled",
                "chain_full_id": recent_full_id,
                "parent_id": recent_full_id,
                "verified": True,
                "manifest_sha256": hashlib.sha256(recent_manifest).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    basebackup_log = tmp_path / "pg-basebackup.log"
    basebackup_log.write_text(
        f"{now_str} ok  32.0M {recent_phys_dir} id={recent_phys_id} kind=incremental tag=scheduled verified=true\n",
        encoding="utf-8",
    )
    incr_trace = tmp_path / "incr.trace"
    incr_script = tmp_path / "pg_incremental_backup.sh"
    _write_fake_incremental_script(incr_script, basebackup_dir, incr_trace)
    launchctl_trace = tmp_path / "launchctl.trace"
    wait_idle = tmp_path / "wait_idle.sh"
    wait_idle.write_text("#!/bin/bash\nexit 0\n")
    wait_idle.chmod(0o755)

    (fake_bin / "launchctl").write_text(
        f"""#!/bin/bash
if [ "${{1:-}}" = "print" ]; then
  exit 113
fi
echo "$*" >> "{launchctl_trace}"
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
    (fake_bin / "docker").write_text(
        """#!/bin/bash
case "$1" in
  exec)
    if echo "$*" | grep -q "src.server.ops.drain"; then
      if echo "$*" | grep -q " status"; then
        echo '{"draining":true,"expired":false,"remaining_seconds":900,"in_progress_conversations":0,"in_progress_subagents":0,"claimed_pending_automations":0,"running_automations":0,"pending_automations":0,"idle":true,"in_progress_items":[]}'
      else
        echo '{"draining":true}'
      fi
      exit 0
    elif echo "$*" | grep -q "DALTON_DRAIN_STOPPED"; then
      echo "DALTON_DRAIN_STOPPED"
      exit 0
    elif echo "$*" | grep -q "DALTON_DRAIN_RESTARTING"; then
      echo "DALTON_DRAIN_RESTARTING"
      exit 0
    elif echo "$*" | grep -q "conversation_threads"; then
      echo "0"
      exit 0
    fi
    ;;
esac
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
        "fake_bin": fake_bin,
        "backup_log": backup_log,
        "basebackup_log": basebackup_log,
        "incr_script": incr_script,
        "incr_trace": incr_trace,
        "launchctl_trace": launchctl_trace,
        "wait_idle": wait_idle,
    }


def _run_deploy(
    env_ctx: dict[str, Path | str],
    tmp_path: Path,
    *,
    args: str = "",
    dalton_fn: str = "printf 'd040'",
    upstream_fn: str = "printf '146'",
    extra_setup: str = "",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    script = f"""
set -uo pipefail
DALTON_DEPLOY_LIB_ONLY=1
source "{_DEPLOY_SCRIPT}"
WAIT_IDLE_SCRIPT="{env_ctx['wait_idle']}"
get_dalton_alembic_version() {{ {dalton_fn}; }}
get_upstream_alembic_version() {{ {upstream_fn}; }}
{extra_setup}
run_deploy_main --local-build {args}
"""
    env = {
        "PATH": f"{env_ctx['fake_bin']}:/bin:/usr/bin",
        "HOME": str(tmp_path),
        "DALTON_REPO_ROOT": str(env_ctx["repo"]),
        "DALTON_PG_BACKUP_LOG": str(env_ctx["backup_log"]),
        "DALTON_PG_BASEBACKUP_LOG": str(env_ctx["basebackup_log"]),
        "DALTON_PG_BASEBACKUP_DETAIL_LOG": str(tmp_path / "pg-basebackup-detail.log"),
        "DALTON_PG_INCREMENTAL_BACKUP_SCRIPT": str(env_ctx["incr_script"]),
        "DALTON_ALEMBIC_QUERY_RETRY_DELAY_S": "0",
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


def test_parse_accepts_positive_minutes_and_rejects_others() -> None:
    ok = _run('parse_deploy_args --reuse-backup-minutes 90 && echo "min=$REUSE_BACKUP_MIN"')
    assert ok.returncode == 0 and "min=90" in ok.stdout
    for bad in ("", "0", "-5", "abc", "1.5"):
        res = _run(f'parse_deploy_args --reuse-backup-minutes "{bad}"')
        assert res.returncode == 2, bad


def test_recent_ok_backup_reuses_only_fresh_ok_lines(tmp_path: Path) -> None:
    log = tmp_path / "backup.log"
    line = "2026-11-21 10:41:49 ok  16G /backups/dalton-pg-20261121-102259.dump"
    log.write_text("2026-11-21 06:26:59 ok  16G /backups/old.dump\n" + line + "\n")
    now = _epoch("2026-11-21 11:00:00")
    fresh = _run(f'recent_ok_backup "{log}" 90 {now}')
    assert fresh.returncode == 0 and fresh.stdout.strip() == line
    stale = _run(f'recent_ok_backup "{log}" 10 {now}')
    assert stale.returncode == 1 and stale.stdout == ""
    log.write_text("2026-11-21 10:55:00 FAILED pg_dump exited 1\n")
    failed = _run(f'recent_ok_backup "{log}" 90 {now}')
    assert failed.returncode == 1
    future = _run(f'recent_ok_backup "{log}" 90 {_epoch("2026-11-21 10:00:00")}')
    assert future.returncode == 1
    missing = _run(f'recent_ok_backup "{tmp_path / "none.log"}" 90 {now}')
    assert missing.returncode == 1


def test_no_pending_migrations_compares_db_revisions_against_target_heads(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo)]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "config", "user.email", "t@example.com"], check=True)
    subprocess.run([*git, "config", "user.name", "Test"], check=True)
    (repo / "src/dalton/migrations/versions").mkdir(parents=True)
    (repo / "migrations/versions").mkdir(parents=True)
    (repo / "src/dalton/migrations/versions/d040_base.py").write_text(
        "revision = 'd040'\ndown_revision = None\n"
    )
    (repo / "migrations/versions/146_base.py").write_text(
        "revision = '146'\ndown_revision = None\n"
    )
    (repo / "app.py").write_text("v1")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "v1"], check=True)

    subprocess.run([*git, "checkout", "-q", "-b", "code-only"], check=True)
    (repo / "app.py").write_text("v2")
    subprocess.run([*git, "commit", "-qam", "code"], check=True)

    subprocess.run([*git, "checkout", "-q", "-b", "with-dalton-mig"], check=True)
    (repo / "src/dalton/migrations/versions/d042_y.py").write_text(
        "revision = 'd042'\ndown_revision = 'd040'\n"
    )
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "dalton mig"], check=True)

    subprocess.run([*git, "checkout", "-q", "-b", "with-upstream-mig", "code-only"], check=True)
    (repo / "migrations/versions/147_y.py").write_text(
        "revision = '147'\ndown_revision = '146'\n"
    )
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "upstream mig"], check=True)
    subprocess.run([*git, "checkout", "-q", "code-only~1"], check=True)

    assert _run('PRE_FF_DALTON_REV=d040 PRE_FF_UPSTREAM_REV=146 no_pending_migrations code-only', cwd=repo).returncode == 0
    assert _run('PRE_FF_DALTON_REV=d040 PRE_FF_UPSTREAM_REV=146 no_pending_migrations with-dalton-mig', cwd=repo).returncode == 1
    assert _run('PRE_FF_DALTON_REV=d040 PRE_FF_UPSTREAM_REV=146 no_pending_migrations with-upstream-mig', cwd=repo).returncode == 1
    unreadable = _run('PRE_FF_DALTON_REV="" PRE_FF_UPSTREAM_REV=146 no_pending_migrations code-only', cwd=repo)
    assert unreadable.returncode == 1
    assert "unreadable" in unreadable.stderr
    assert _run('PRE_FF_DALTON_REV=d040 PRE_FF_UPSTREAM_REV=146 no_pending_migrations no-such-ref', cwd=repo).returncode == 1


def test_target_migration_heads_resolves_unique_heads_and_rejects_multiple_heads(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo)]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "config", "user.email", "t@example.com"], check=True)
    subprocess.run([*git, "config", "user.name", "Test"], check=True)
    (repo / "src/dalton/migrations/versions").mkdir(parents=True)
    (repo / "migrations/versions").mkdir(parents=True)
    (repo / "src/dalton/migrations/versions/d001_init.py").write_text(
        '"""Docstring mentioning revision = "fake"."""\n'
        'revision: str = "d001"\n'
        "down_revision = None\n"
    )
    (repo / "migrations/versions/145_init.py").write_text(
        "revision = '145'\ndown_revision = None\n"
    )
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "base"], check=True)
    base_sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()

    # Non-linear Dalton chain (d001 -> d003 -> d002) and merged upstream chain (145 -> {146a, 146b} -> 147)
    subprocess.run([*git, "checkout", "-q", "-b", "target-ok"], check=True)
    (repo / "src/dalton/migrations/versions/d003_mid.py").write_text(
        'revision = "d003"\ndown_revision: str = "d001"\n'
    )
    (repo / "src/dalton/migrations/versions/d002_head.py").write_text(
        'revision = "d002"\ndown_revision = "d003"\n'
    )
    (repo / "migrations/versions/146a_left.py").write_text(
        "revision = '146a'\ndown_revision = '145'\n"
    )
    (repo / "migrations/versions/146b_right.py").write_text(
        "revision = '146b'\ndown_revision = '145'\n"
    )
    (repo / "migrations/versions/147_merge.py").write_text(
        "from typing import Sequence, Union\n"
        "revision: str = '147'\n"
        "down_revision: Union[str, Sequence[str], None] = ('146a', '146b')\n"
    )
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "ok heads"], check=True)
    ok_sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()

    # Two heads in Dalton chain
    subprocess.run([*git, "checkout", "-q", "-b", "two-dalton-heads", base_sha], check=True)
    (repo / "src/dalton/migrations/versions/d002a_left.py").write_text(
        "revision = 'd002a'\ndown_revision = 'd001'\n"
    )
    (repo / "src/dalton/migrations/versions/d002b_right.py").write_text(
        "revision = 'd002b'\ndown_revision = 'd001'\n"
    )
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "two dalton heads"], check=True)
    bad_dalton_sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()

    # Two heads in upstream chain
    subprocess.run([*git, "checkout", "-q", "-b", "two-upstream-heads", base_sha], check=True)
    (repo / "migrations/versions/146a_left.py").write_text(
        "revision = '146a'\ndown_revision = '145'\n"
    )
    (repo / "migrations/versions/146b_right.py").write_text(
        "revision = '146b'\ndown_revision = '145'\n"
    )
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "two upstream heads"], check=True)
    bad_upstream_sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()

    # Working tree stays on base_sha; target_migration_heads reads directly from git history
    subprocess.run([*git, "checkout", "-q", base_sha], check=True)

    res_ok = _run(f'target_migration_heads "{ok_sha}"', cwd=repo)
    assert res_ok.returncode == 0, res_ok.stderr
    assert res_ok.stdout.strip() == "d002 147"

    res_bad_d = _run(f'target_migration_heads "{bad_dalton_sha}"', cwd=repo)
    assert res_bad_d.returncode != 0
    assert "expected 1 head, found 2" in res_bad_d.stderr
    assert "d002a" in res_bad_d.stderr and "d002b" in res_bad_d.stderr

    res_bad_u = _run(f'target_migration_heads "{bad_upstream_sha}"', cwd=repo)
    assert res_bad_u.returncode != 0
    assert "expected 1 head, found 2" in res_bad_u.stderr
    assert "146a" in res_bad_u.stderr and "146b" in res_bad_u.stderr

    # Also validate against the actual repository HEAD
    real_heads = _run("target_migration_heads HEAD", cwd=_REPO_ROOT)
    assert real_heads.returncode == 0, real_heads.stderr
    dalton_head, upstream_head = real_heads.stdout.strip().split()
    assert dalton_head.startswith("d")
    assert upstream_head.isdigit()


def test_run_deploy_main_fetches_once_and_deploys_pinned_target_even_if_remote_advances(
    tmp_path: Path,
) -> None:
    ctx = _setup_deploy_env(tmp_path)
    seed = Path(ctx["seed"])
    repo = Path(ctx["repo"])
    fake_bin = Path(ctx["fake_bin"])
    launchctl_trace = Path(ctx["launchctl_trace"])

    # Push v2 (code-only, same migration heads d040/146)
    (seed / "app.py").write_text("v2\n")
    subprocess.run(["git", "-C", str(seed), "commit", "-qam", "v2 code only"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)
    v2 = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    # Wrap git to count fetches and push a late v3 migration commit right after the first fetch
    real_git = subprocess.check_output(["which", "git"], text=True).strip()
    fetch_log = tmp_path / "fetch.log"
    pushed_marker = tmp_path / "pushed_v3"
    (fake_bin / "git").write_text(
        f"""#!/bin/bash
if [ "${{1:-}}" = "fetch" ]; then
  echo "fetch:$*" >> "{fetch_log}"
  "{real_git}" "$@"
  rc=$?
  if [ "$rc" -eq 0 ] && [ ! -f "{pushed_marker}" ]; then
    touch "{pushed_marker}"
    cat > "{seed}/src/dalton/migrations/versions/d042_late.py" <<'EOF'
revision = 'd042'
down_revision = 'd040'
EOF
    "{real_git}" -C "{seed}" add src/dalton/migrations/versions/d042_late.py
    "{real_git}" -C "{seed}" commit -q -m "v3 late migration"
    "{real_git}" -C "{seed}" push -q origin dalton/main
  fi
  exit "$rc"
fi
exec "{real_git}" "$@"
"""
    )
    (fake_bin / "git").chmod(0o755)

    res = _run_deploy(ctx, tmp_path, args="--reuse-backup-minutes 60")
    assert res.returncode == 0, res.stdout + res.stderr
    assert fetch_log.read_text().splitlines() == ["fetch:fetch -q origin"]
    assert f"deploy target: {v2}" in res.stdout
    assert "backup: reusing" in res.stdout
    assert not launchctl_trace.exists()
    assert "migrating_deploy=0" in res.stdout
    deployed_head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    remote_head = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()
    assert deployed_head == v2
    assert remote_head != v2


def test_run_deploy_main_retry_when_code_already_at_target_but_db_behind_requires_backup(
    tmp_path: Path,
) -> None:
    ctx = _setup_deploy_env(tmp_path)
    seed = Path(ctx["seed"])
    repo = Path(ctx["repo"])
    launchctl_trace = Path(ctx["launchctl_trace"])

    # Push v2 with a new Dalton migration and fast-forward repo already to v2 (simulating retry)
    (seed / "src/dalton/migrations/versions/d042_retry.py").write_text(
        "revision = 'd042'\ndown_revision = 'd040'\n"
    )
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "v2 migration"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)
    v2 = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    subprocess.run(["git", "-C", str(repo), "pull", "-q", "--ff-only"], check=True)
    assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == v2

    # DB is still at old d040/146
    res = _run_deploy(
        ctx,
        tmp_path,
        args="--reuse-backup-minutes 60",
        dalton_fn="printf 'd040'",
        upstream_fn="printf '146'",
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "backup: cannot reuse" in res.stdout
    assert Path(ctx["incr_trace"]).read_text().splitlines() == ["--incremental --tag deploy"]
    assert not launchctl_trace.exists()
    assert "migrating_deploy=1" in res.stdout


def test_run_deploy_main_reuses_backup_when_db_matches_target_heads(tmp_path: Path) -> None:
    ctx = _setup_deploy_env(tmp_path)
    seed = Path(ctx["seed"])
    repo = Path(ctx["repo"])
    launchctl_trace = Path(ctx["launchctl_trace"])

    (seed / "app.py").write_text("v2\n")
    subprocess.run(["git", "-C", str(seed), "commit", "-qam", "v2 code only"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)
    v2 = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    res = _run_deploy(
        ctx,
        tmp_path,
        args="--reuse-backup-minutes 60",
        dalton_fn="printf 'd040'",
        upstream_fn="printf '146'",
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "backup: reusing" in res.stdout
    assert not launchctl_trace.exists()
    assert "migrating_deploy=0" in res.stdout
    assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == v2


def test_run_deploy_main_treats_unreadable_db_version_as_migrating_and_forces_backup(
    tmp_path: Path,
) -> None:
    ctx = _setup_deploy_env(tmp_path)
    seed = Path(ctx["seed"])
    launchctl_trace = Path(ctx["launchctl_trace"])

    (seed / "app.py").write_text("v2\n")
    subprocess.run(["git", "-C", str(seed), "commit", "-qam", "v2 code only"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)

    res = _run_deploy(
        ctx,
        tmp_path,
        args="--reuse-backup-minutes 60",
        dalton_fn="return 1",
        upstream_fn="printf '146'",
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "DB version unreadable" in res.stdout
    assert "backup: cannot reuse" in res.stdout
    assert Path(ctx["incr_trace"]).read_text().splitlines() == ["--incremental --tag deploy"]
    assert not launchctl_trace.exists()
    assert "migrating_deploy=1" in res.stdout


def test_run_deploy_main_aborts_before_deploy_when_target_has_multiple_heads(
    tmp_path: Path,
) -> None:
    ctx = _setup_deploy_env(tmp_path)
    seed = Path(ctx["seed"])
    repo = Path(ctx["repo"])
    v1 = str(ctx["v1"])
    launchctl_trace = Path(ctx["launchctl_trace"])

    (seed / "src/dalton/migrations/versions/d042a_left.py").write_text(
        "revision = 'd042a'\ndown_revision = 'd040'\n"
    )
    (seed / "src/dalton/migrations/versions/d042b_right.py").write_text(
        "revision = 'd042b'\ndown_revision = 'd040'\n"
    )
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "two dalton heads"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)

    # Even without --reuse-backup-minutes, deploy must abort before backup and before ff
    res = _run_deploy(ctx, tmp_path, args="")
    assert res.returncode != 0
    assert "expected 1 head, found 2" in res.stderr
    assert not launchctl_trace.exists()
    assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == v1
    assert os.path.exists(repo / "app.py")


def test_run_deploy_main_rejects_local_ahead_or_diverged_checkout(tmp_path: Path) -> None:
    # Case A: local checkout is ahead of origin/dalton/main with an unpushed migration commit
    ctx_a = _setup_deploy_env(tmp_path / "ahead")
    repo_a = Path(ctx_a["repo"])
    launchctl_a = Path(ctx_a["launchctl_trace"])
    (repo_a / "src/dalton/migrations/versions/d049_local.py").write_text(
        "revision = 'd049'\ndown_revision = 'd040'\n"
    )
    subprocess.run(["git", "-C", str(repo_a), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo_a), "commit", "-q", "-m", "local ahead"], check=True)
    local_ahead_sha = subprocess.check_output(["git", "-C", str(repo_a), "rev-parse", "HEAD"], text=True).strip()

    res_a = _run_deploy(ctx_a, tmp_path / "ahead", args="--reuse-backup-minutes 60")
    assert res_a.returncode != 0
    assert "生产检出上有不在 origin/dalton/main 里的提交，先处理再部署" in res_a.stderr
    assert not launchctl_a.exists()
    assert subprocess.check_output(["git", "-C", str(repo_a), "rev-parse", "HEAD"], text=True).strip() == local_ahead_sha

    # Case B: local checkout diverged from origin/dalton/main
    ctx_b = _setup_deploy_env(tmp_path / "diverged")
    seed_b = Path(ctx_b["seed"])
    repo_b = Path(ctx_b["repo"])
    launchctl_b = Path(ctx_b["launchctl_trace"])
    (seed_b / "app.py").write_text("remote-v2\n")
    subprocess.run(["git", "-C", str(seed_b), "commit", "-qam", "remote v2"], check=True)
    subprocess.run(["git", "-C", str(seed_b), "push", "-q", "origin", "dalton/main"], check=True)
    (repo_b / "local.txt").write_text("diverged\n")
    subprocess.run(["git", "-C", str(repo_b), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo_b), "commit", "-q", "-m", "local diverged"], check=True)
    local_div_sha = subprocess.check_output(["git", "-C", str(repo_b), "rev-parse", "HEAD"], text=True).strip()

    res_b = _run_deploy(ctx_b, tmp_path / "diverged", args="--reuse-backup-minutes 60")
    assert res_b.returncode != 0
    assert "生产检出上有不在 origin/dalton/main 里的提交，先处理再部署" in res_b.stderr
    assert not launchctl_b.exists()
    assert subprocess.check_output(["git", "-C", str(repo_b), "rev-parse", "HEAD"], text=True).strip() == local_div_sha


def test_run_deploy_main_post_ff_head_mismatch_enters_failure_handler(tmp_path: Path) -> None:
    ctx = _setup_deploy_env(tmp_path)
    seed = Path(ctx["seed"])
    repo = Path(ctx["repo"])
    v1 = str(ctx["v1"])
    fake_bin = Path(ctx["fake_bin"])

    (seed / "app.py").write_text("v2\n")
    subprocess.run(["git", "-C", str(seed), "commit", "-qam", "v2"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)

    # Simulate git merge --ff-only exiting 0 without advancing HEAD to TARGET
    real_git = subprocess.check_output(["which", "git"], text=True).strip()
    (fake_bin / "git").write_text(
        f"""#!/bin/bash
if [ "${{1:-}}" = "merge" ]; then
  exit 0
fi
exec "{real_git}" "$@"
"""
    )
    (fake_bin / "git").chmod(0o755)

    res = _run_deploy(ctx, tmp_path, args="--reuse-backup-minutes 60")
    assert res.returncode != 0
    assert "does not match TARGET" in res.stderr
    assert "AUTO-REVERT ABORTED" in res.stdout
    assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == v1


def test_target_migration_heads_rejects_missing_down_revision_and_aborts_deploy(tmp_path: Path) -> None:
    ctx = _setup_deploy_env(tmp_path)
    seed = Path(ctx["seed"])
    repo = Path(ctx["repo"])
    v1 = str(ctx["v1"])
    launchctl_trace = Path(ctx["launchctl_trace"])

    # Case 1: linear chain with deleted parent revision d040 (d042 still references d040)
    (seed / "src/dalton/migrations/versions/d042_orphan.py").write_text(
        "revision = 'd042'\ndown_revision = 'd040'\n"
    )
    (seed / "src/dalton/migrations/versions/d040_base.py").unlink()
    subprocess.run(["git", "-C", str(seed), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "missing linear parent"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)
    missing_linear_sha = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    res_linear = _run(f'target_migration_heads "{missing_linear_sha}"', cwd=seed)
    assert res_linear.returncode != 0
    assert "missing down_revision" in res_linear.stderr
    assert "d040" in res_linear.stderr

    # Full deploy must abort before backup and before ff
    res_deploy = _run_deploy(ctx, tmp_path, args="")
    assert res_deploy.returncode != 0
    assert "d040" in res_deploy.stderr
    assert not launchctl_trace.exists()
    assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == v1

    # Case 2: merge migration with tuple down_revision where one item is missing
    subprocess.run(["git", "-C", str(seed), "checkout", "-q", "-b", "missing-merge", v1], check=True)
    (seed / "migrations/versions/147a_left.py").write_text(
        "revision = '147a'\ndown_revision = '146'\n"
    )
    (seed / "migrations/versions/148_merge.py").write_text(
        "revision = '148'\ndown_revision = ('147a', '147b_missing')\n"
    )
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "missing merge parent"], check=True)
    missing_merge_sha = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    res_merge = _run(f'target_migration_heads "{missing_merge_sha}"', cwd=seed)
    assert res_merge.returncode != 0
    assert "missing down_revision" in res_merge.stderr
    assert "147b_missing" in res_merge.stderr


def test_run_deploy_main_accepts_db_revision_from_target_not_present_in_pre_ff_tree(
    tmp_path: Path,
) -> None:
    """DB is already upgraded to d047 (not in pre-ff working tree d040); real
    _query_alembic_version_table accepts format-valid d047 and allows backup reuse.
    """
    ctx = _setup_deploy_env(tmp_path)
    seed = Path(ctx["seed"])
    repo = Path(ctx["repo"])
    fake_bin = Path(ctx["fake_bin"])
    launchctl_trace = Path(ctx["launchctl_trace"])

    (seed / "src/dalton/migrations/versions/d047_pre_applied.py").write_text(
        "revision = 'd047'\ndown_revision = 'd040'\n"
    )
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "v2 d047"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)
    v2 = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    # Fake docker returns d047 and 146 through the real _query_alembic_version_table path
    (fake_bin / "docker").write_text(
        """#!/bin/bash
case "$1" in
  exec)
    if echo "$*" | grep -q "src.server.ops.drain"; then
      if echo "$*" | grep -q " status"; then
        echo '{"draining":true,"expired":false,"remaining_seconds":900,"in_progress_conversations":0,"in_progress_subagents":0,"claimed_pending_automations":0,"running_automations":0,"pending_automations":0,"idle":true,"in_progress_items":[]}'
      else
        echo '{"draining":true}'
      fi
      exit 0
    elif echo "$*" | grep -q "DALTON_DRAIN_STOPPED"; then
      echo "DALTON_DRAIN_STOPPED"
      exit 0
    elif echo "$*" | grep -q "DALTON_DRAIN_RESTARTING"; then
      echo "DALTON_DRAIN_RESTARTING"
      exit 0
    elif echo "$*" | grep -q "alembic_version_dalton"; then
      echo "d047"
      exit 0
    elif echo "$*" | grep -q "alembic_version"; then
      echo "146"
      exit 0
    elif echo "$*" | grep -q "conversation_threads"; then
      echo "0"
      exit 0
    fi
    ;;
esac
exit 0
"""
    )
    (fake_bin / "docker").chmod(0o755)

    script = f"""
set -uo pipefail
DALTON_DEPLOY_LIB_ONLY=1
source "{_DEPLOY_SCRIPT}"
WAIT_IDLE_SCRIPT="{ctx['wait_idle']}"
run_deploy_main --local-build --reuse-backup-minutes 60
"""
    res = subprocess.run(
        ["bash", "-c", script],
        env={
            "PATH": f"{fake_bin}:/bin:/usr/bin",
            "HOME": str(tmp_path),
            "DALTON_REPO_ROOT": str(repo),
            "DALTON_PG_BACKUP_LOG": str(ctx["backup_log"]),
            "DALTON_PG_BASEBACKUP_LOG": str(ctx["basebackup_log"]),
            "DALTON_PG_BASEBACKUP_DETAIL_LOG": str(tmp_path / "pg-basebackup-detail.log"),
            "DALTON_PG_INCREMENTAL_BACKUP_SCRIPT": str(ctx["incr_script"]),
            "DALTON_ALEMBIC_QUERY_RETRY_DELAY_S": "0",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "pre-deploy migrations: dalton=d047, upstream=146" in res.stdout
    assert "backup: reusing" in res.stdout
    assert not launchctl_trace.exists()
    assert "migrating_deploy=0" in res.stdout
    assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == v2


def test_run_deploy_main_post_ff_compute_migrating_failure_prints_manual_revert(
    tmp_path: Path,
) -> None:
    ctx = _setup_deploy_env(tmp_path)
    seed = Path(ctx["seed"])
    repo = Path(ctx["repo"])

    (seed / "app.py").write_text("v2\n")
    subprocess.run(["git", "-C", str(seed), "commit", "-qam", "v2"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)
    v2 = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    res = _run_deploy(
        ctx,
        tmp_path,
        args="--reuse-backup-minutes 60",
        extra_setup="compute_migrating_deploy() { return 1; }",
    )
    assert res.returncode != 0
    assert "treating as migrating deploy" in res.stderr
    assert "AUTO-REVERT ABORTED" in res.stdout
    assert "git reset --keep" in res.stdout
    # Must NOT auto-reset code after fast-forward when post-ff parsing fails
    assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == v2


def test_target_migration_heads_parses_chinese_migration_under_lc_all_c(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo)]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "config", "user.email", "t@example.com"], check=True)
    subprocess.run([*git, "config", "user.name", "Test"], check=True)
    (repo / "src/dalton/migrations/versions").mkdir(parents=True)
    (repo / "migrations/versions").mkdir(parents=True)
    (repo / "src/dalton/migrations/versions/d030_channel_gateway.py").write_text(
        '"""飞书网关配置迁移 — §1.2"""\n'
        "# 包含中文注释和全角标点：生产环境必须用 UTF-8 解析\n"
        "revision = 'd030'\n"
        "down_revision = None\n",
        encoding="utf-8",
    )
    (repo / "migrations/versions/146_zh.py").write_text(
        '"""上游迁移中文说明 — 测试"""\n'
        "revision = '146'\n"
        "down_revision = None\n",
        encoding="utf-8",
    )
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "zh migrations"], check=True)

    script = f"""
set -uo pipefail
DALTON_DEPLOY_LIB_ONLY=1
source "{_DEPLOY_SCRIPT}"
target_migration_heads HEAD
"""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "LC_ALL": "C",
        "LANG": "C",
        "PYTHONCOERCECLOCALE": "0",
        "PYTHONUTF8": "0",
    }
    res = subprocess.run(
        ["bash", "-c", script],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "d030 146"


def test_resolve_deploy_python_prefers_repo_venv_and_checks_min_version(tmp_path: Path) -> None:
    real_python = str(_REPO_ROOT / ".venv/bin/python")
    fake_repo = tmp_path / "repo"
    fake_venv_bin = fake_repo / ".venv/bin"
    fake_venv_bin.mkdir(parents=True)
    venv_py = fake_venv_bin / "python"
    venv_py.symlink_to(real_python)

    bad_bin = tmp_path / "bad_bin"
    bad_bin.mkdir()
    (bad_bin / "python3").write_text("#!/bin/bash\nexit 99\n")
    (bad_bin / "python3").chmod(0o755)

    # 1. Prefers REPO_ROOT/.venv/bin/python even when PATH has a broken python3 first
    res_venv = subprocess.run(
        [
            "bash",
            "-c",
            f'set -uo pipefail; DALTON_DEPLOY_LIB_ONLY=1; source "{_DEPLOY_SCRIPT}"; _resolve_deploy_python',
        ],
        env={
            "PATH": f"{bad_bin}:/bin:/usr/bin",
            "HOME": str(tmp_path),
            "DALTON_REPO_ROOT": str(fake_repo),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_venv.returncode == 0, res_venv.stderr
    assert res_venv.stdout.strip() == str(venv_py)

    # 2. Falls back to python3 (>= 3.11) on PATH when .venv/bin/python does not exist
    no_venv_repo = tmp_path / "no_venv_repo"
    no_venv_repo.mkdir()
    good_bin = tmp_path / "good_bin"
    good_bin.mkdir()
    (good_bin / "python3").symlink_to(real_python)
    res_fallback = subprocess.run(
        [
            "bash",
            "-c",
            f'set -uo pipefail; DALTON_DEPLOY_LIB_ONLY=1; source "{_DEPLOY_SCRIPT}"; _resolve_deploy_python',
        ],
        env={
            "PATH": f"{good_bin}:/bin:/usr/bin",
            "HOME": str(tmp_path),
            "DALTON_REPO_ROOT": str(no_venv_repo),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_fallback.returncode == 0, res_fallback.stderr
    assert res_fallback.stdout.strip() == str(good_bin / "python3")

    # 3. Rejects Python < 3.11
    old_bin = tmp_path / "old_bin"
    old_bin.mkdir()
    (old_bin / "python3").write_text(
        """#!/bin/bash
if [[ "$*" == *"print("* ]]; then
  echo "3.10"
  exit 0
fi
exit 1
"""
    )
    (old_bin / "python3").chmod(0o755)
    res_old = subprocess.run(
        [
            "bash",
            "-c",
            f'set -uo pipefail; DALTON_DEPLOY_LIB_ONLY=1; source "{_DEPLOY_SCRIPT}"; _resolve_deploy_python',
        ],
        env={
            "PATH": f"{old_bin}:/bin:/usr/bin",
            "HOME": str(tmp_path),
            "DALTON_REPO_ROOT": str(no_venv_repo),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_old.returncode != 0
    assert "Python >= 3.11 required" in res_old.stderr
    assert "(3.10)" in res_old.stderr


def test_run_deploy_main_rejects_uncommitted_files_in_migration_dirs(tmp_path: Path) -> None:
    # Case 1: untracked migration file in src/dalton/migrations/versions (even when DB matches TARGET)
    ctx_u = _setup_deploy_env(tmp_path / "untracked")
    seed_u = Path(ctx_u["seed"])
    repo_u = Path(ctx_u["repo"])
    v1_u = str(ctx_u["v1"])
    launchctl_u = Path(ctx_u["launchctl_trace"])
    (seed_u / "app.py").write_text("v2\n")
    subprocess.run(["git", "-C", str(seed_u), "commit", "-qam", "v2"], check=True)
    subprocess.run(["git", "-C", str(seed_u), "push", "-q", "origin", "dalton/main"], check=True)
    (repo_u / "src/dalton/migrations/versions/d049_stray.py").write_text(
        "revision = 'd049'\ndown_revision = 'd040'\n"
    )
    res_u = _run_deploy(ctx_u, tmp_path / "untracked", args="--reuse-backup-minutes 60")
    assert res_u.returncode != 0
    assert "d049_stray.py" in res_u.stderr
    assert not launchctl_u.exists()
    assert subprocess.check_output(["git", "-C", str(repo_u), "rev-parse", "HEAD"], text=True).strip() == v1_u

    # Case 2: modified tracked file in migrations/versions
    ctx_m = _setup_deploy_env(tmp_path / "modified")
    seed_m = Path(ctx_m["seed"])
    repo_m = Path(ctx_m["repo"])
    v1_m = str(ctx_m["v1"])
    launchctl_m = Path(ctx_m["launchctl_trace"])
    (seed_m / "app.py").write_text("v2\n")
    subprocess.run(["git", "-C", str(seed_m), "commit", "-qam", "v2"], check=True)
    subprocess.run(["git", "-C", str(seed_m), "push", "-q", "origin", "dalton/main"], check=True)
    (repo_m / "migrations/versions/146_base.py").write_text(
        "revision = '146'\ndown_revision = None\n# local edit\n"
    )
    res_m = _run_deploy(ctx_m, tmp_path / "modified", args="")
    assert res_m.returncode != 0
    assert "146_base.py" in res_m.stderr
    assert not launchctl_m.exists()
    assert subprocess.check_output(["git", "-C", str(repo_m), "rev-parse", "HEAD"], text=True).strip() == v1_m

    # Case 3: staged file in src/dalton/migrations/versions
    ctx_s = _setup_deploy_env(tmp_path / "staged")
    seed_s = Path(ctx_s["seed"])
    repo_s = Path(ctx_s["repo"])
    v1_s = str(ctx_s["v1"])
    launchctl_s = Path(ctx_s["launchctl_trace"])
    (seed_s / "app.py").write_text("v2\n")
    subprocess.run(["git", "-C", str(seed_s), "commit", "-qam", "v2"], check=True)
    subprocess.run(["git", "-C", str(seed_s), "push", "-q", "origin", "dalton/main"], check=True)
    staged_file = repo_s / "src/dalton/migrations/versions/d050_staged.py"
    staged_file.write_text("revision = 'd050'\ndown_revision = 'd040'\n")
    subprocess.run(["git", "-C", str(repo_s), "add", str(staged_file)], check=True)
    res_s = _run_deploy(ctx_s, tmp_path / "staged", args="")
    assert res_s.returncode != 0
    assert "d050_staged.py" in res_s.stderr
    assert not launchctl_s.exists()
    assert subprocess.check_output(["git", "-C", str(repo_s), "rev-parse", "HEAD"], text=True).strip() == v1_s


def test_target_migration_heads_rejects_cycles_and_missing_down_revision(tmp_path: Path) -> None:
    ctx = _setup_deploy_env(tmp_path)
    seed = Path(ctx["seed"])
    repo = Path(ctx["repo"])
    v1 = str(ctx["v1"])
    launchctl_trace = Path(ctx["launchctl_trace"])

    # Case 1: two revisions mutually referencing each other (disconnected cycle alongside valid d040)
    (seed / "src/dalton/migrations/versions/d047_cycle_a.py").write_text(
        "revision = 'd047'\ndown_revision = 'd048'\n"
    )
    (seed / "src/dalton/migrations/versions/d048_cycle_b.py").write_text(
        "revision = 'd048'\ndown_revision = 'd047'\n"
    )
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "mutual cycle"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)
    cycle_sha = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    res_cycle = _run(f'target_migration_heads "{cycle_sha}"', cwd=seed)
    assert res_cycle.returncode != 0
    assert "图不完整" in res_cycle.stderr
    assert "d047" in res_cycle.stderr and "d048" in res_cycle.stderr

    # Full deploy aborts before backup and ff
    res_deploy_cycle = _run_deploy(ctx, tmp_path, args="")
    assert res_deploy_cycle.returncode != 0
    assert "图不完整" in res_deploy_cycle.stderr
    assert not launchctl_trace.exists()
    assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == v1

    # Case 2: file missing down_revision assignment
    subprocess.run(["git", "-C", str(seed), "checkout", "-q", "-b", "missing-down", v1], check=True)
    (seed / "src/dalton/migrations/versions/d042_no_down.py").write_text("revision = 'd042'\n")
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "missing down_revision"], check=True)
    missing_down_sha = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    res_missing_down = _run(f'target_migration_heads "{missing_down_sha}"', cwd=seed)
    assert res_missing_down.returncode != 0
    assert "missing down_revision" in res_missing_down.stderr
    assert "d042_no_down.py" in res_missing_down.stderr

    # Case 3: cycle reachable from the unique head (d049 -> d047 -> d048 -> d047)
    subprocess.run(["git", "-C", str(seed), "checkout", "-q", "-b", "head-cycle", v1], check=True)
    (seed / "src/dalton/migrations/versions/d040_base.py").unlink()
    (seed / "src/dalton/migrations/versions/d047_a.py").write_text(
        "revision = 'd047'\ndown_revision = 'd048'\n"
    )
    (seed / "src/dalton/migrations/versions/d048_b.py").write_text(
        "revision = 'd048'\ndown_revision = 'd047'\n"
    )
    (seed / "src/dalton/migrations/versions/d049_head.py").write_text(
        "revision = 'd049'\ndown_revision = 'd047'\n"
    )
    subprocess.run(["git", "-C", str(seed), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "head cycle"], check=True)
    head_cycle_sha = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    res_head_cycle = _run(f'target_migration_heads "{head_cycle_sha}"', cwd=seed)
    assert res_head_cycle.returncode != 0
    assert "图不完整" in res_head_cycle.stderr


def test_run_deploy_main_reads_db_versions_after_wait_idle_and_before_fetch(tmp_path: Path) -> None:
    ctx = _setup_deploy_env(tmp_path)
    seed = Path(ctx["seed"])
    fake_bin = Path(ctx["fake_bin"])
    wait_idle = Path(ctx["wait_idle"])
    order_log = tmp_path / "order.log"

    (seed / "app.py").write_text("v2\n")
    subprocess.run(["git", "-C", str(seed), "commit", "-qam", "v2"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)

    wait_idle.write_text(f'#!/bin/bash\necho "wait_idle" >> "{order_log}"\nexit 0\n')
    wait_idle.chmod(0o755)

    real_git = subprocess.check_output(["which", "git"], text=True).strip()
    (fake_bin / "git").write_text(
        f"""#!/bin/bash
if [ "${{1:-}}" = "fetch" ]; then
  echo "git_fetch" >> "{order_log}"
fi
exec "{real_git}" "$@"
"""
    )
    (fake_bin / "git").chmod(0o755)

    res = _run_deploy(
        ctx,
        tmp_path,
        args="--wait-full-idle --reuse-backup-minutes 60",
        dalton_fn=f'echo "read_dalton" >> "{order_log}"; printf "d040"',
        upstream_fn=f'echo "read_upstream" >> "{order_log}"; printf "146"',
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert order_log.read_text().splitlines() == [
        "wait_idle",
        "read_dalton",
        "read_upstream",
        "git_fetch",
    ]

    # When wait_idle fails, DB versions are not read and git fetch is not run
    order_log.unlink()
    wait_idle.write_text(f'#!/bin/bash\necho "wait_idle_fail" >> "{order_log}"\nexit 1\n')
    wait_idle.chmod(0o755)
    res_busy = _run_deploy(
        ctx,
        tmp_path,
        args="--wait-full-idle --reuse-backup-minutes 60",
        dalton_fn=f'echo "read_dalton" >> "{order_log}"; printf "d040"',
        upstream_fn=f'echo "read_upstream" >> "{order_log}"; printf "146"',
    )
    assert res_busy.returncode != 0
    assert order_log.read_text().splitlines() == ["wait_idle_fail"]


def test_check_clean_migration_dirs_catches_gitignored_files_and_excludes_only_pycache_and_pyc(
    tmp_path: Path,
) -> None:
    ctx = _setup_deploy_env(tmp_path)
    seed = Path(ctx["seed"])
    repo = Path(ctx["repo"])
    v1 = str(ctx["v1"])
    launchctl_trace = Path(ctx["launchctl_trace"])

    # Commit .gitignore matching repo patterns (.env.*, __pycache__/, *.pyc)
    (seed / ".gitignore").write_text(".env.*\n__pycache__/\n*.pyc\n")
    (seed / "app.py").write_text("v2\n")
    subprocess.run(["git", "-C", str(seed), "add", ".gitignore", "app.py"], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "v2 gitignore"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)
    v2 = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    # Copy .gitignore into repo working tree or pull? Keep repo at v1 with local .gitignore committed first
    # so repo knows .env.* is ignored before deploy.
    (repo / ".gitignore").write_text(".env.*\n__pycache__/\n*.pyc\n")
    # Put .gitignore into .git/info/exclude so repo stays at v1 without local commits
    (repo / ".gitignore").unlink()
    (repo / ".git/info/exclude").write_text(".env.*\n__pycache__/\n*.pyc\n")

    # 1. Ignored migration-like Python file (.env.d049.bak.py) must be caught and abort deploy
    ignored_py = repo / "src/dalton/migrations/versions/.env.d049.bak.py"
    ignored_py.write_text("revision = 'd049'\ndown_revision = 'd040'\n")
    res_ignored = _run_deploy(ctx, tmp_path, args="--reuse-backup-minutes 60")
    assert res_ignored.returncode != 0
    assert ".env.d049.bak.py" in res_ignored.stderr
    assert not launchctl_trace.exists()
    assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == v1

    ignored_py.unlink()

    # 1b. An untracked finance pack migration is caught the same way
    finance_dir = repo / "src/packs/finance/migrations/versions"
    finance_dir.mkdir(parents=True, exist_ok=True)
    finance_py = finance_dir / "0002_extra.py"
    finance_py.write_text("revision = '0002'\ndown_revision = '0001'\n")
    res_finance = _run_deploy(ctx, tmp_path, args="--reuse-backup-minutes 60")
    assert res_finance.returncode != 0
    assert "0002_extra.py" in res_finance.stderr
    assert not launchctl_trace.exists()
    finance_py.unlink()

    # 2. Removing the ignored .py file and leaving __pycache__/ + *.pyc must be allowed
    pycache = repo / "src/dalton/migrations/versions/__pycache__"
    pycache.mkdir()
    (pycache / "d040_base.cpython-312.pyc").write_bytes(b"bytecode")
    (repo / "migrations/versions/146_base.pyc").write_bytes(b"bytecode")
    res_clean = _run_deploy(ctx, tmp_path, args="--reuse-backup-minutes 60")
    assert res_clean.returncode == 0, res_clean.stdout + res_clean.stderr
    assert "backup: reusing" in res_clean.stdout
    assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == v2


def test_run_deploy_main_rechecks_migrations_before_backend_restart(tmp_path: Path) -> None:
    # Case 1: ignored/untracked file added to migration dir during frontend build stops before backend restart
    ctx1 = _setup_deploy_env(tmp_path / "dirty_during_build")
    seed1 = Path(ctx1["seed"])
    repo1 = Path(ctx1["repo"])
    v1_1 = str(ctx1["v1"])
    fake_bin1 = Path(ctx1["fake_bin"])
    docker_trace1 = tmp_path / "dirty_during_build/docker.trace"
    (repo1 / ".git/info/exclude").write_text(".env.*\n__pycache__/\n*.pyc\n")

    (fake_bin1 / "docker").write_text(
        f"""#!/bin/bash
echo "docker:$*" >> "{docker_trace1}"
case "$1" in
  exec)
    if echo "$*" | grep -q "conversation_threads"; then
      echo "0"
      exit 0
    fi
    ;;
esac
exit 0
"""
    )
    (fake_bin1 / "docker").chmod(0o755)

    (seed1 / "scripts/dalton/build_frontend_prod.sh").write_text(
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
cat > src/dalton/migrations/versions/.env.d049.bak.py <<'EOF'
revision = 'd049'
down_revision = 'd040'
EOF
echo 'OK: Production bundle'
exit 0
"""
    )
    subprocess.run(["git", "-C", str(seed1), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed1), "commit", "-q", "-m", "v2 build drops ignored mig"], check=True)
    subprocess.run(["git", "-C", str(seed1), "push", "-q", "origin", "dalton/main"], check=True)

    res1 = _run_deploy(ctx1, tmp_path / "dirty_during_build", args="--reuse-backup-minutes 60")
    assert res1.returncode != 0
    assert ".env.d049.bak.py" in res1.stderr
    assert "pre-restart migration directory check failed" in res1.stderr
    assert "backend not restarted" in res1.stderr
    d1 = docker_trace1.read_text() if docker_trace1.exists() else ""
    assert "restart dalton-langalpha-backend-1" not in d1
    assert "compose up" not in d1
    assert subprocess.check_output(["git", "-C", str(repo1), "rev-parse", "HEAD"], text=True).strip() == v1_1

    # Case 2: new migration committed to HEAD during frontend build (clean tree, changed head) stops before restart
    ctx2 = _setup_deploy_env(tmp_path / "head_changed_during_build")
    seed2 = Path(ctx2["seed"])
    repo2 = Path(ctx2["repo"])
    v1_2 = str(ctx2["v1"])
    fake_bin2 = Path(ctx2["fake_bin"])
    docker_trace2 = tmp_path / "head_changed_during_build/docker.trace"

    (fake_bin2 / "docker").write_text(
        f"""#!/bin/bash
echo "docker:$*" >> "{docker_trace2}"
case "$1" in
  exec)
    if echo "$*" | grep -q "conversation_threads"; then
      echo "0"
      exit 0
    fi
    ;;
esac
exit 0
"""
    )
    (fake_bin2 / "docker").chmod(0o755)

    (seed2 / "scripts/dalton/build_frontend_prod.sh").write_text(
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
if [ ! -f src/dalton/migrations/versions/d049_mid_build.py ]; then
  cat > src/dalton/migrations/versions/d049_mid_build.py <<'EOF'
revision = 'd049'
down_revision = 'd040'
EOF
  git add src/dalton/migrations/versions/d049_mid_build.py
  git commit -q -m "mid-build migration commit"
fi
echo 'OK: Production bundle'
exit 0
"""
    )
    subprocess.run(["git", "-C", str(seed2), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed2), "commit", "-q", "-m", "v2 build commits d049"], check=True)
    subprocess.run(["git", "-C", str(seed2), "push", "-q", "origin", "dalton/main"], check=True)

    res2 = _run_deploy(ctx2, tmp_path / "head_changed_during_build", args="--reuse-backup-minutes 60")
    assert res2.returncode != 0
    assert "pre-restart migration heads (d049 146) differ from pre-backup target heads (d040 146)" in res2.stderr
    assert "backend not restarted" in res2.stderr
    d2 = docker_trace2.read_text() if docker_trace2.exists() else ""
    assert "restart dalton-langalpha-backend-1" not in d2
    assert "compose up" not in d2
    assert subprocess.check_output(["git", "-C", str(repo2), "rev-parse", "HEAD"], text=True).strip() == v1_2


def test_target_migration_heads_matches_alembic_rule_and_detects_double_underscore_file(
    tmp_path: Path,
) -> None:
    ctx = _setup_deploy_env(tmp_path)
    seed = Path(ctx["seed"])
    launchctl_trace = Path(ctx["launchctl_trace"])

    # __init__.py must be excluded, while __draft_d049.py and _single_147.py must be included like Alembic
    (seed / "src/dalton/migrations/versions/__init__.py").write_text("# package marker\n")
    (seed / "src/dalton/migrations/versions/__draft_d049.py").write_text(
        "revision = 'd049'\ndown_revision = 'd040'\n"
    )
    (seed / "migrations/versions/__init__.py").write_text("# package marker\n")
    (seed / "migrations/versions/_draft_147.py").write_text(
        "revision = '147'\ndown_revision = '146'\n"
    )
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "v2 __draft_d049"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)
    v2 = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    heads = _run(f'target_migration_heads "{v2}"', cwd=seed)
    assert heads.returncode == 0, heads.stderr
    assert heads.stdout.strip() == "d049 147"

    # Full deploy with DB still at d040/146 must NOT reuse backup and must mark migrating_deploy=1
    res = _run_deploy(ctx, tmp_path, args="--reuse-backup-minutes 60")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "target migration heads: d049 147" in res.stdout
    assert "backup: cannot reuse" in res.stdout
    assert Path(ctx["incr_trace"]).read_text().splitlines() == ["--incremental --tag deploy"]
    assert not launchctl_trace.exists()
    assert "migrating_deploy=1" in res.stdout


def _write_fake_incremental_script(
    script_path: Path,
    base_dir: Path,
    trace_file: Path,
    *,
    backup_id: str = "incr-20261202-153000Z-deploy",
    full_id: str = "full-20261201-090000Z-weekly",
    fail_rc: int = 0,
    corrupt_manifest: bool = False,
) -> Path:
    script_path.parent.mkdir(parents=True, exist_ok=True)
    fdir = base_dir / full_id
    bdir = base_dir / backup_id
    meta_dir = base_dir / "meta"
    script_path.write_text(
        f"""#!/bin/bash
set -euo pipefail
echo "$*" >> "{trace_file}"
if [ "{fail_rc}" -ne 0 ]; then
  echo "$(date '+%F %T') fail rc={fail_rc} mode=incremental tag=deploy simulated incremental failure"
  exit "{fail_rc}"
fi
mkdir -p "{fdir}" "{bdir}" "{meta_dir}"
printf '{{"PostgreSQL-Backup-Manifest-Version":2,"backup_id":"{full_id}"}}\\n' > "{fdir}/backup_manifest"
_fsha="$(shasum -a 256 "{fdir}/backup_manifest" | awk '{{print $1}}')"
printf '{{"backup_id":"{full_id}","kind":"full","tag":"weekly","chain_full_id":"{full_id}","parent_id":null,"verified":true,"manifest_sha256":"%s"}}\\n' "$_fsha" > "{meta_dir}/{full_id}.json"
printf '{{"PostgreSQL-Backup-Manifest-Version":2,"backup_id":"{backup_id}"}}\\n' > "{bdir}/backup_manifest"
_msha="$(shasum -a 256 "{bdir}/backup_manifest" | awk '{{print $1}}')"
if [ "{1 if corrupt_manifest else 0}" = "1" ]; then
  _msha="0000000000000000000000000000000000000000000000000000000000000000"
fi
printf '{{"backup_id":"{backup_id}","kind":"incremental","tag":"deploy","chain_full_id":"{full_id}","parent_id":"{full_id}","verified":true,"manifest_sha256":"%s"}}\\n' "$_msha" > "{meta_dir}/{backup_id}.json"
echo "$(date '+%F %T') ok  32.0M {bdir} id={backup_id} kind=incremental tag=deploy verified=true"
""",
        encoding="utf-8",
    )
    script_path.chmod(0o755)
    return bdir


def test_recent_ok_backup_finds_latest_ok_line_past_trailing_fail_progress_stderr_and_blanks(
    tmp_path: Path,
) -> None:
    log = tmp_path / "pg-backup.log"
    ok_line = "2026-12-02 04:14:22 ok  7.4G /backups/dalton-pg-20261202-030000.dump set=20261202-030000"
    now = _epoch("2026-12-02 10:48:00")  # 393 min after 04:14 -> within 480 min

    for suffix_label, trailing in (
        ("trailing_fail", "\n2026-12-02 08:20:01 fail rc=1 set=20261202-082000-deploy-99 lock_timeout\n"),
        ("trailing_progress", "\n[backup] exporting snapshot...\n"),
        ("trailing_stderr", "\nWarning: some stderr noise from launchd\n"),
        ("trailing_blank_lines", "\n\n   \n"),
        ("mixed_trailing", "\n[backup] starting\n2026-12-02 09:00:00 fail rc=1 mount_check\n\n"),
    ):
        log.write_text(
            "2026-12-01 04:10:00 ok  7.1G /backups/old.dump set=20261201-030000\n"
            + ok_line
            + trailing,
            encoding="utf-8",
        )
        res = _run(f'recent_ok_backup "{log}" 480 {now}')
        assert res.returncode == 0, f"{suffix_label}: rc={res.returncode} stderr={res.stderr}"
        assert res.stdout.strip() == ok_line, suffix_label

    # Stale ok line followed by recent fail must STILL be rejected (window exceeded)
    stale_now = _epoch("2026-12-02 13:00:00")  # 525 min > 480 min
    log.write_text(
        ok_line + "\n2026-12-02 12:30:00 fail rc=1 set=late\n",
        encoding="utf-8",
    )
    res_stale = _run(f'recent_ok_backup "{log}" 480 {stale_now}')
    assert res_stale.returncode == 1


def test_run_deploy_main_reuse_backup_only_reuses_verified_physical_backups_and_ignores_dump(
    tmp_path: Path,
) -> None:
    ts_ok = (datetime.now() - timedelta(minutes=120)).strftime("%Y-%m-%d %H:%M:%S")
    ts_fail = (datetime.now() - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")

    # Case 1: Only a recent logical .dump exists (no verified physical backup) -> must NOT reuse dump;
    # takes a fresh incremental physical backup instead and records physical restore point.
    c1 = tmp_path / "dump_only_not_reused"
    c1.mkdir()
    ctx1 = _setup_deploy_env(c1)
    seed1 = Path(ctx1["seed"])
    (seed1 / "app.py").write_text("v2-code-only\n")
    subprocess.run(["git", "-C", str(seed1), "commit", "-qam", "v2"], check=True)
    subprocess.run(["git", "-C", str(seed1), "push", "-q", "origin", "dalton/main"], check=True)

    Path(ctx1["backup_log"]).write_text(
        f"{ts_ok} ok  16G /backups/dalton-pg-0414.dump\n",
        encoding="utf-8",
    )
    empty_basebackup_log1 = c1 / "empty-pg-basebackup.log"
    empty_basebackup_log1.write_text("", encoding="utf-8")
    incr_trace1 = c1 / "incr1.trace"
    incr_script1 = c1 / "fake_pg_incr1.sh"
    incr_id1 = "incr-20261202-153100Z-deploy"
    incr_dir1 = _write_fake_incremental_script(incr_script1, c1 / "pg-base-1", incr_trace1, backup_id=incr_id1)

    res1 = _run_deploy(
        ctx1,
        c1,
        args="--reuse-backup-minutes 480",
        extra_env={
            "DALTON_PG_BASEBACKUP_LOG": str(empty_basebackup_log1),
            "DALTON_PG_INCREMENTAL_BACKUP_SCRIPT": str(incr_script1),
        },
    )
    assert res1.returncode == 0, res1.stdout + res1.stderr
    assert "backup: cannot reuse" in res1.stdout
    assert "backup: reusing" not in res1.stdout
    assert incr_trace1.read_text(encoding="utf-8").splitlines() == ["--incremental --tag deploy"]
    assert f"backup_kind=incremental, backup_id={incr_id1}, backup_path={incr_dir1}" in res1.stdout
    assert "backup_kind=dump" not in res1.stdout
    assert not Path(ctx1["launchctl_trace"]).exists()

    # Case 2: Verified incremental physical backup with trailing fail & blank lines -> reused within window
    c2 = tmp_path / "incremental_reused_past_trailing_fail"
    c2.mkdir()
    ctx2 = _setup_deploy_env(c2)
    seed2 = Path(ctx2["seed"])
    (seed2 / "app.py").write_text("v2-code-only\n")
    subprocess.run(["git", "-C", str(seed2), "commit", "-qam", "v2"], check=True)
    subprocess.run(["git", "-C", str(seed2), "push", "-q", "origin", "dalton/main"], check=True)

    base_dir2 = c2 / "pg-base-2"
    full_id2 = "full-20261201-093000Z-weekly"
    full_dir2 = base_dir2 / full_id2
    incr_id2 = "incr-20261202-093000Z-scheduled"
    incr_dir2 = base_dir2 / incr_id2
    meta_dir2 = base_dir2 / "meta"
    full_dir2.mkdir(parents=True)
    incr_dir2.mkdir(parents=True)
    meta_dir2.mkdir(parents=True)
    full_manifest2 = b'{"PostgreSQL-Backup-Manifest-Version":2,"backup_id":"full-20261201-093000Z-weekly"}\n'
    (full_dir2 / "backup_manifest").write_bytes(full_manifest2)
    (meta_dir2 / f"{full_id2}.json").write_text(
        json.dumps(
            {
                "backup_id": full_id2,
                "kind": "full",
                "tag": "weekly",
                "chain_full_id": full_id2,
                "parent_id": None,
                "verified": True,
                "manifest_sha256": hashlib.sha256(full_manifest2).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    manifest_bytes2 = b'{"PostgreSQL-Backup-Manifest-Version":2,"backup_id":"incr-20261202-093000Z-scheduled"}\n'
    (incr_dir2 / "backup_manifest").write_bytes(manifest_bytes2)
    (meta_dir2 / f"{incr_id2}.json").write_text(
        json.dumps(
            {
                "backup_id": incr_id2,
                "kind": "incremental",
                "tag": "scheduled",
                "chain_full_id": full_id2,
                "parent_id": full_id2,
                "verified": True,
                "manifest_sha256": hashlib.sha256(manifest_bytes2).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    ts_incr = (datetime.now() - timedelta(minutes=90)).strftime("%Y-%m-%d %H:%M:%S")
    basebackup_log2 = c2 / "pg-basebackup-2.log"
    basebackup_log2.write_text(
        f"{ts_incr} ok  32.0M {incr_dir2} id={incr_id2} kind=incremental tag=scheduled verified=true\n"
        f"{ts_fail} fail rc=1 mode=incremental tag=scheduled mount_check\n\n",
        encoding="utf-8",
    )
    # Even if a newer .dump exists in pg-backup.log, physical backup is used
    ts_newer_dump = (datetime.now() - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
    Path(ctx2["backup_log"]).write_text(f"{ts_newer_dump} ok  16G /backups/newer.dump\n", encoding="utf-8")

    res2 = _run_deploy(
        ctx2,
        c2,
        args="--reuse-backup-minutes 480",
        extra_env={"DALTON_PG_BASEBACKUP_LOG": str(basebackup_log2)},
    )
    assert res2.returncode == 0, res2.stdout + res2.stderr
    assert "backup: reusing (no migrations to deploy, incremental physical backup within 480 min):" in res2.stdout
    assert f"backup_kind=incremental, backup_id={incr_id2}, backup_path={incr_dir2}" in res2.stdout
    assert not Path(ctx2["incr_trace"]).exists()
    assert not Path(ctx2["launchctl_trace"]).exists()

    # Case 3: Verified full physical backup in pg-basebackup.log -> also reused within window
    c3 = tmp_path / "full_physical_reused"
    c3.mkdir()
    ctx3 = _setup_deploy_env(c3)
    seed3 = Path(ctx3["seed"])
    (seed3 / "app.py").write_text("v2-code-only\n")
    subprocess.run(["git", "-C", str(seed3), "commit", "-qam", "v2"], check=True)
    subprocess.run(["git", "-C", str(seed3), "push", "-q", "origin", "dalton/main"], check=True)

    base_dir3 = c3 / "pg-base-3"
    full_id3 = "full-20261202-093000Z-weekly"
    full_dir3 = base_dir3 / full_id3
    meta_dir3 = base_dir3 / "meta"
    full_dir3.mkdir(parents=True)
    meta_dir3.mkdir(parents=True)
    manifest_bytes3 = b'{"PostgreSQL-Backup-Manifest-Version":2,"backup_id":"full-20261202-093000Z-weekly"}\n'
    (full_dir3 / "backup_manifest").write_bytes(manifest_bytes3)
    (meta_dir3 / f"{full_id3}.json").write_text(
        json.dumps(
            {
                "backup_id": full_id3,
                "kind": "full",
                "tag": "weekly",
                "chain_full_id": full_id3,
                "parent_id": None,
                "verified": True,
                "manifest_sha256": hashlib.sha256(manifest_bytes3).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    basebackup_log3 = c3 / "pg-basebackup-3.log"
    basebackup_log3.write_text(
        f"{ts_incr} ok  4.2G {full_dir3} id={full_id3} kind=full tag=weekly verified=true\n",
        encoding="utf-8",
    )
    res3 = _run_deploy(
        ctx3,
        c3,
        args="--reuse-backup-minutes 480",
        extra_env={"DALTON_PG_BASEBACKUP_LOG": str(basebackup_log3)},
    )
    assert res3.returncode == 0, res3.stdout + res3.stderr
    assert "backup: reusing (no migrations to deploy, full physical backup within 480 min):" in res3.stdout
    assert f"backup_kind=full, backup_id={full_id3}, backup_path={full_dir3}" in res3.stdout
    assert not Path(ctx3["incr_trace"]).exists()
    assert not Path(ctx3["launchctl_trace"]).exists()


def test_run_deploy_main_uses_incremental_backup_and_aborts_with_ops_alert_on_failure(
    tmp_path: Path,
) -> None:
    # Case 1: Migrating deploy succeeds with incremental physical backup -> no com.dalton.pg-backup kickstart,
    # deploy record contains incremental restore point, and basebackup log records the summary line.
    c1 = tmp_path / "incr_ok_migrating"
    c1.mkdir()
    ctx1 = _setup_deploy_env(c1)
    seed1 = Path(ctx1["seed"])
    (seed1 / "src/dalton/migrations/versions/d041_new.py").write_text(
        "revision = 'd041'\ndown_revision = 'd040'\n"
    )
    subprocess.run(["git", "-C", str(seed1), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed1), "commit", "-q", "-m", "v2 migration"], check=True)
    subprocess.run(["git", "-C", str(seed1), "push", "-q", "origin", "dalton/main"], check=True)

    base_dir1 = c1 / "pg-base-run"
    incr_trace1 = c1 / "incr1.trace"
    incr_script1 = c1 / "pg_incremental_backup1.sh"
    incr_id1 = "incr-20261202-155000Z-deploy"
    incr_dir1 = _write_fake_incremental_script(incr_script1, base_dir1, incr_trace1, backup_id=incr_id1)
    basebackup_log1 = c1 / "pg-basebackup-run.log"

    res1 = _run_deploy(
        ctx1,
        c1,
        extra_env={
            "DALTON_PG_INCREMENTAL_BACKUP_SCRIPT": str(incr_script1),
            "DALTON_PG_BASEBACKUP_LOG": str(basebackup_log1),
        },
    )
    assert res1.returncode == 0, res1.stdout + res1.stderr
    assert incr_trace1.read_text(encoding="utf-8").splitlines() == ["--incremental --tag deploy"]
    assert not Path(ctx1["launchctl_trace"]).exists()
    assert f"backup_kind=incremental, backup_id={incr_id1}, backup_path={incr_dir1}" in res1.stdout
    assert "migrating_deploy=1" in res1.stdout
    assert basebackup_log1.is_file()
    assert f"id={incr_id1} kind=incremental tag=deploy verified=true" in basebackup_log1.read_text(encoding="utf-8")

    # Case 2: Incremental physical backup fails -> prints reason, sends ops alert (code=backup_failed,
    # token via stdin not argv), exits non-zero without touching production or calling com.dalton.pg-backup.
    c2 = tmp_path / "incr_fail_abort"
    c2.mkdir()
    ctx2 = _setup_deploy_env(c2)
    seed2 = Path(ctx2["seed"])
    repo2 = Path(ctx2["repo"])
    v1_2 = str(ctx2["v1"])
    (seed2 / "app.py").write_text("v2-abort\n")
    subprocess.run(["git", "-C", str(seed2), "commit", "-qam", "v2"], check=True)
    subprocess.run(["git", "-C", str(seed2), "push", "-q", "origin", "dalton/main"], check=True)

    alert_args_file2 = c2 / "curl_alert_args.txt"
    alert_stdin_file2 = c2 / "curl_alert_stdin.txt"
    gw_env2 = c2 / "channel-gateway.env"
    gw_env2.write_text('INTERNAL_SERVICE_TOKEN="secret-ops-token-123"\n', encoding="utf-8")
    (Path(ctx2["fake_bin"]) / "curl").write_text(
        f"""#!/bin/bash
printf '%s\\n' "$*" >> "{alert_args_file2}"
if echo "$*" | grep -q "/internal/ops-alerts"; then
  cat >> "{alert_stdin_file2}"
fi
echo 200
exit 0
""",
        encoding="utf-8",
    )
    (Path(ctx2["fake_bin"]) / "curl").chmod(0o755)

    incr_trace2 = c2 / "incr2.trace"
    incr_script2 = c2 / "pg_incremental_backup_fail.sh"
    _write_fake_incremental_script(incr_script2, c2 / "pg-base-2", incr_trace2, fail_rc=1)

    res2 = _run_deploy(
        ctx2,
        c2,
        extra_env={
            "DALTON_PG_INCREMENTAL_BACKUP_SCRIPT": str(incr_script2),
            "DALTON_CHANNEL_GATEWAY_ENV_FILE": str(gw_env2),
        },
    )
    assert res2.returncode != 0
    assert incr_trace2.read_text(encoding="utf-8").splitlines() == ["--incremental --tag deploy"]
    assert "incremental physical backup failed" in res2.stderr
    assert "simulated incremental failure" in res2.stderr
    assert "aborting deploy (production untouched)" in res2.stderr
    assert "ops-alert sent (code=backup_failed, http=200)" in res2.stderr
    assert not Path(ctx2["launchctl_trace"]).exists()
    assert subprocess.check_output(["git", "-C", str(repo2), "rev-parse", "HEAD"], text=True).strip() == v1_2
    args_text2 = alert_args_file2.read_text(encoding="utf-8")
    assert "/internal/ops-alerts" in args_text2
    assert '"code": "backup_failed"' in args_text2 or '"code":"backup_failed"' in args_text2
    assert "simulated incremental failure" in args_text2
    assert "secret-ops-token-123" not in args_text2
    assert "X-Service-Token: secret-ops-token-123" in alert_stdin_file2.read_text(encoding="utf-8")

    # Case 3: Incremental backup exits 0 but manifest SHA-256 mismatches metadata -> aborts with ops alert,
    # no fallback to com.dalton.pg-backup, production untouched.
    c3 = tmp_path / "incr_corrupt_abort"
    c3.mkdir()
    ctx3 = _setup_deploy_env(c3)
    seed3 = Path(ctx3["seed"])
    repo3 = Path(ctx3["repo"])
    v1_3 = str(ctx3["v1"])
    (seed3 / "app.py").write_text("v2-corrupt\n")
    subprocess.run(["git", "-C", str(seed3), "commit", "-qam", "v2"], check=True)
    subprocess.run(["git", "-C", str(seed3), "push", "-q", "origin", "dalton/main"], check=True)

    alert_args_file3 = c3 / "curl_alert_args.txt"
    (Path(ctx3["fake_bin"]) / "curl").write_text(
        f"""#!/bin/bash
printf '%s\\n' "$*" >> "{alert_args_file3}"
echo 200
exit 0
""",
        encoding="utf-8",
    )
    (Path(ctx3["fake_bin"]) / "curl").chmod(0o755)

    incr_trace3 = c3 / "incr3.trace"
    incr_script3 = c3 / "pg_incremental_backup_corrupt.sh"
    _write_fake_incremental_script(incr_script3, c3 / "pg-base-3", incr_trace3, corrupt_manifest=True)

    res3 = _run_deploy(
        ctx3,
        c3,
        extra_env={
            "DALTON_PG_INCREMENTAL_BACKUP_SCRIPT": str(incr_script3),
            "INTERNAL_SERVICE_TOKEN": "env-ops-token-456",
        },
    )
    assert res3.returncode != 0
    assert "incremental physical backup verification failed" in res3.stderr
    assert "manifest SHA-256 mismatch" in res3.stderr
    assert "aborting deploy (production untouched)" in res3.stderr
    assert "ops-alert sent (code=backup_failed, http=200)" in res3.stderr
    assert not Path(ctx3["launchctl_trace"]).exists()
    assert subprocess.check_output(["git", "-C", str(repo3), "rev-parse", "HEAD"], text=True).strip() == v1_3
    args_text3 = alert_args_file3.read_text(encoding="utf-8")
    assert "/internal/ops-alerts" in args_text3
    assert "env-ops-token-456" not in args_text3


def test_rollback_hints_and_usage_reflect_physical_backup_only(
    tmp_path: Path,
) -> None:
    usage_res = _run("usage")
    assert usage_res.returncode == 0
    assert "physical backup (incremental or full)" in usage_res.stdout
    assert "does not fall back to com.dalton.pg-backup" in usage_res.stdout
    assert "aborts deploy with an ops" in usage_res.stdout

    ctx = _setup_deploy_env(tmp_path)
    seed = Path(ctx["seed"])
    (seed / "src/dalton/migrations/versions/d041_fail.py").write_text(
        "revision = 'd041'\ndown_revision = 'd040'\n"
    )
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "v2 migration"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)

    base_dir = tmp_path / "pg-base-rb"
    incr_trace = tmp_path / "incr-rb.trace"
    incr_script = tmp_path / "pg_incremental_backup_rb.sh"
    incr_id = "incr-20261202-160000Z-deploy"
    incr_dir = _write_fake_incremental_script(incr_script, base_dir, incr_trace, backup_id=incr_id)

    # Trigger post-ff failure (compute_migrating_deploy fails -> enters revert_deploy -> manual instructions)
    res = _run_deploy(
        ctx,
        tmp_path,
        extra_setup="compute_migrating_deploy() { return 1; }",
        extra_env={"DALTON_PG_INCREMENTAL_BACKUP_SCRIPT": str(incr_script)},
    )
    assert res.returncode != 0
    assert "AUTO-REVERT ABORTED" in res.stdout
    assert f"backup_kind=incremental, backup_id={incr_id}, backup_path={incr_dir}" in res.stdout
    assert "bash scripts/dalton/ops/prod/pg_incremental_backup.sh --incremental --tag pre-revert" in res.stdout
    assert "verified=true" in res.stdout
    assert "tail -n 3 ~/Library/Logs/dalton-pg-basebackup.log" not in res.stdout
    assert "停写后的当前库快照" in res.stdout
    assert "恢复到部署前" in res.stdout
    assert f'bash scripts/dalton/ops/prod/pg_incremental_restore.sh --target {incr_id} --backup-dir "{base_dir}"' in res.stdout
    assert "--target <backup_id>" not in res.stdout
    assert "scripts/dalton/ops/prod/PG_INCREMENTAL_BACKUP_RUNBOOK.md" in res.stdout
    assert "com.dalton.pg-backup" not in res.stdout
    assert "完整逻辑导出" not in res.stdout
    assert not Path(ctx["launchctl_trace"]).exists()

    # Manual revert instructions with empty DEPLOY_BACKUP_ID must NOT print <backup_id> placeholder
    no_id_res = _run(
        f'REPO_ROOT="{ctx["repo"]}"; PRE_FF="{ctx["v1"]}"; TARGET="{ctx["v1"]}"; '
        f'DEPLOY_BACKUP_ID=""; DEPLOY_BACKUP_PATH=""; PRE_FF_DALTON_REV=""; PRE_FF_UPSTREAM_REV=""; '
        f'get_dalton_alembic_version() {{ return 1; }}; get_upstream_alembic_version() {{ return 1; }}; '
        f'_print_manual_revert_instructions "测试原因" "{ctx["v1"]}" "" ""',
        cwd=Path(ctx["repo"]),
    )
    assert no_id_res.returncode == 0, no_id_res.stderr
    assert "<backup_id>" not in no_id_res.stdout
    assert "未记录部署前物理还原点 ID" in no_id_res.stdout
    assert "tail -n 3 ~/Library/Logs/dalton-pg-basebackup.log" not in no_id_res.stdout


def test_dump_migration_heads_succeeds_under_pipefail_without_sigpipe(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    dump_file = tmp_path / "sample.dump"
    dump_file.write_bytes(b"PGDMP-test")

    # Emit many trailing lines after the COPY block so an early-exiting awk/head would trigger SIGPIPE (141)
    (fake_bin / "docker").write_text(
        """#!/bin/bash
if [[ "$*" == *"alembic_version_dalton"* ]]; then
  echo "COPY public.alembic_version_dalton (version_num) FROM stdin;"
  echo "d069"
  echo "\\."
else
  echo "COPY public.alembic_version (version_num) FROM stdin;"
  echo "156"
  echo "\\."
fi
for i in $(seq 1 2000); do
  echo "-- trailing pg_restore comment padding line $i 0123456789abcdef0123456789abcdef"
done
exit 0
""",
        encoding="utf-8",
    )
    (fake_bin / "docker").chmod(0o755)

    res = subprocess.run(
        [
            "bash",
            "-c",
            f'set -uo pipefail; DALTON_DEPLOY_LIB_ONLY=1; source "{_DEPLOY_SCRIPT}"; _dump_migration_heads "{dump_file}"',
        ],
        env={"PATH": f"{fake_bin}:/bin:/usr/bin", "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "dalton=d069 upstream=156"


def _write_physical_backup_node(
    base_dir: Path,
    *,
    backup_id: str,
    kind: str,
    chain_full_id: str,
    parent_id: str | None,
    manifest_bytes: bytes | None = None,
    manifest_sha256: str | None = None,
    verified: bool = True,
) -> Path:
    bdir = base_dir / backup_id
    meta_dir = base_dir / "meta"
    bdir.mkdir(parents=True, exist_ok=True)
    meta_dir.mkdir(parents=True, exist_ok=True)
    raw = manifest_bytes if manifest_bytes is not None else (
        f'{{"PostgreSQL-Backup-Manifest-Version":2,"backup_id":"{backup_id}"}}\n'.encode("utf-8")
    )
    (bdir / "backup_manifest").write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest() if manifest_sha256 is None else manifest_sha256
    (meta_dir / f"{backup_id}.json").write_text(
        json.dumps(
            {
                "backup_id": backup_id,
                "kind": kind,
                "tag": "scheduled",
                "chain_full_id": chain_full_id,
                "parent_id": parent_id,
                "verified": verified,
                "manifest_sha256": sha,
            }
        ),
        encoding="utf-8",
    )
    return bdir


def test_verify_incremental_backup_artifact_validates_full_chain_parent_and_meta_dir(
    tmp_path: Path,
) -> None:
    import shutil

    base_dir = tmp_path / "pg-base"
    full_id = "full-20261201-010000Z-weekly"
    incr1_id = "incr-20261202-010000Z-scheduled"
    incr2_id = "incr-20261202-060000Z-scheduled"

    full_dir = _write_physical_backup_node(
        base_dir, backup_id=full_id, kind="full", chain_full_id=full_id, parent_id=None
    )
    _write_physical_backup_node(
        base_dir, backup_id=incr1_id, kind="incremental", chain_full_id=full_id, parent_id=full_id
    )
    incr2_dir = _write_physical_backup_node(
        base_dir, backup_id=incr2_id, kind="incremental", chain_full_id=full_id, parent_id=incr1_id
    )
    ok_line = f"2026-12-02 06:00:00 ok  32.0M {incr2_dir} id={incr2_id} kind=incremental tag=scheduled verified=true"

    # 1. Complete chain full -> incr1 -> incr2 passes
    r_ok = _run(f'REPO_ROOT="{_REPO_ROOT}"; _verify_incremental_backup_artifact "{ok_line}"')
    assert r_ok.returncode == 0, r_ok.stderr

    # 2. Missing manifest_sha256 in metadata fails
    meta_incr2 = base_dir / "meta" / f"{incr2_id}.json"
    orig_meta2 = meta_incr2.read_text(encoding="utf-8")
    meta2_no_sha = json.loads(orig_meta2)
    meta2_no_sha["manifest_sha256"] = ""
    meta_incr2.write_text(json.dumps(meta2_no_sha), encoding="utf-8")
    r_no_sha = _run(f'REPO_ROOT="{_REPO_ROOT}"; _verify_incremental_backup_artifact "{ok_line}"')
    assert r_no_sha.returncode != 0
    assert "manifest_sha256" in r_no_sha.stderr
    meta_incr2.write_text(orig_meta2, encoding="utf-8")

    # 3. Missing intermediate incremental metadata fails
    meta_incr1 = base_dir / "meta" / f"{incr1_id}.json"
    orig_meta1 = meta_incr1.read_text(encoding="utf-8")
    meta_incr1.unlink()
    r_mid_missing = _run(f'REPO_ROOT="{_REPO_ROOT}"; _verify_incremental_backup_artifact "{ok_line}"')
    assert r_mid_missing.returncode != 0
    assert "chain verification failed" in r_mid_missing.stderr
    meta_incr1.write_text(orig_meta1, encoding="utf-8")

    # 4. Missing parent full backup directory fails
    shutil.rmtree(full_dir)
    r_parent_dir_missing = _run(f'REPO_ROOT="{_REPO_ROOT}"; _verify_incremental_backup_artifact "{ok_line}"')
    assert r_parent_dir_missing.returncode != 0
    assert "chain verification failed" in r_parent_dir_missing.stderr

    # 5. Missing meta/ directory entirely fails
    shutil.rmtree(base_dir / "meta")
    r_meta_dir_missing = _run(f'REPO_ROOT="{_REPO_ROOT}"; _verify_incremental_backup_artifact "{ok_line}"')
    assert r_meta_dir_missing.returncode != 0
    assert "metadata directory missing" in r_meta_dir_missing.stderr


def test_reuse_backup_picks_newest_valid_candidate_in_window_before_fresh_backup(
    tmp_path: Path,
) -> None:
    import shutil

    ts_older = (datetime.now() - timedelta(minutes=90)).strftime("%Y-%m-%d %H:%M:%S")
    ts_newer = (datetime.now() - timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S")

    # Case A: Newest ok entry in window has a broken parent chain, older full in window is intact ->
    # picks the older valid full backup without taking a fresh incremental backup.
    c1 = tmp_path / "fallback_to_older_valid"
    c1.mkdir()
    ctx1 = _setup_deploy_env(c1)
    seed1 = Path(ctx1["seed"])
    (seed1 / "app.py").write_text("v2-code-only\n")
    subprocess.run(["git", "-C", str(seed1), "commit", "-qam", "v2"], check=True)
    subprocess.run(["git", "-C", str(seed1), "push", "-q", "origin", "dalton/main"], check=True)

    bdir1 = c1 / "pg-base-candidates"
    good_full_id = "full-20261202-090000Z-weekly"
    good_full_dir = _write_physical_backup_node(
        bdir1, backup_id=good_full_id, kind="full", chain_full_id=good_full_id, parent_id=None
    )
    missing_full_id = "full-20261201-090000Z-deleted"
    broken_incr_id = "incr-20261202-101000Z-scheduled"
    broken_incr_dir = _write_physical_backup_node(
        bdir1,
        backup_id=broken_incr_id,
        kind="incremental",
        chain_full_id=missing_full_id,
        parent_id=missing_full_id,
    )
    log1 = c1 / "basebackup-candidates.log"
    log1.write_text(
        f"{ts_older} ok  4.0G {good_full_dir} id={good_full_id} kind=full tag=weekly verified=true\n"
        f"{ts_newer} ok  32.0M {broken_incr_dir} id={broken_incr_id} kind=incremental tag=scheduled verified=true\n",
        encoding="utf-8",
    )

    res1 = _run_deploy(
        ctx1,
        c1,
        args="--reuse-backup-minutes 240",
        extra_env={"DALTON_PG_BASEBACKUP_LOG": str(log1)},
    )
    assert res1.returncode == 0, res1.stdout + res1.stderr
    assert "artifact verification failed:" in res1.stdout
    assert f"backup: reusing (no migrations to deploy, full physical backup within 240 min):" in res1.stdout
    assert f"backup_kind=full, backup_id={good_full_id}, backup_path={good_full_dir}" in res1.stdout
    assert not Path(ctx1["incr_trace"]).exists()

    # Case B: All candidates in window fail verification -> takes a fresh incremental physical backup.
    shutil.rmtree(good_full_dir)
    c2 = tmp_path / "all_candidates_invalid"
    c2.mkdir()
    ctx2 = _setup_deploy_env(c2)
    seed2 = Path(ctx2["seed"])
    (seed2 / "app.py").write_text("v2-code-only\n")
    subprocess.run(["git", "-C", str(seed2), "commit", "-qam", "v2"], check=True)
    subprocess.run(["git", "-C", str(seed2), "push", "-q", "origin", "dalton/main"], check=True)

    res2 = _run_deploy(
        ctx2,
        c2,
        args="--reuse-backup-minutes 240",
        extra_env={"DALTON_PG_BASEBACKUP_LOG": str(log1)},
    )
    assert res2.returncode == 0, res2.stdout + res2.stderr
    assert "backup: reusing (" not in res2.stdout
    assert "taking a fresh incremental physical backup" in res2.stdout
    assert Path(ctx2["incr_trace"]).read_text(encoding="utf-8").splitlines() == ["--incremental --tag deploy"]


def test_resumed_deploy_without_backup_id_takes_physical_backup_or_aborts_before_restart(
    tmp_path: Path,
) -> None:
    import sys

    def _run_resumed_case(case_dir: Path, *, backup_fail_rc: int) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
        case_dir.mkdir()
        ctx = _setup_deploy_env(case_dir)
        seed = Path(ctx["seed"])
        repo = Path(ctx["repo"])
        v1 = str(ctx["v1"])

        (seed / "src/dalton/migrations/versions/d041_switch.py").write_text(
            "revision = 'd041'\ndown_revision = 'd040'\n", encoding="utf-8"
        )
        subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
        subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "v2 migration"], check=True)
        subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "dalton/main"], check=True)
        v2 = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()
        # Old script already fast-forwarded working tree to TARGET before re-exec
        subprocess.run(["git", "-C", str(repo), "pull", "-q", "--ff-only"], check=True)
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == v2

        events_trace = case_dir / "events.trace"
        (Path(ctx["fake_bin"]) / "docker").write_text(
            f"""#!/bin/bash
echo "docker:$*" >> "{events_trace}"
case "$1" in
  exec)
    if echo "$*" | grep -q "src.server.ops.drain"; then
      if echo "$*" | grep -q " status"; then
        echo '{{"draining":true,"expired":false,"remaining_seconds":900,"in_progress_conversations":0,"in_progress_subagents":0,"claimed_pending_automations":0,"running_automations":0,"pending_automations":0,"idle":true,"in_progress_items":[]}}'
      else
        echo '{{"draining":true}}'
      fi
      exit 0
    elif echo "$*" | grep -q "DALTON_DRAIN_STOPPED"; then
      echo "DALTON_DRAIN_STOPPED"
      exit 0
    elif echo "$*" | grep -q "DALTON_DRAIN_RESTARTING"; then
      echo "DALTON_DRAIN_RESTARTING"
      exit 0
    elif echo "$*" | grep -q "alembic_version_dalton"; then
      echo "d041"
      exit 0
    elif echo "$*" | grep -q "alembic_version"; then
      echo "146"
      exit 0
    fi
    ;;
esac
exit 0
""",
            encoding="utf-8",
        )
        (Path(ctx["fake_bin"]) / "docker").chmod(0o755)

        incr_trace = case_dir / "resumed_incr.trace"
        incr_script = case_dir / "resumed_incr_backup.sh"
        incr_id = "incr-20261202-resumed-switch"
        _write_fake_incremental_script(
            incr_script,
            case_dir / "pg-base-resumed",
            incr_trace,
            backup_id=incr_id,
            fail_rc=backup_fail_rc,
        )
        # Also record backup invocation order into events_trace
        orig_incr = incr_script.read_text(encoding="utf-8")
        incr_script.write_text(
            orig_incr.replace(
                f'echo "$*" >> "{incr_trace}"',
                f'echo "$*" >> "{incr_trace}"\necho "backup:$*" >> "{events_trace}"',
                1,
            ),
            encoding="utf-8",
        )
        incr_script.chmod(0o755)

        # Legacy protocol-2 state file WITHOUT DEPLOY_BACKUP_ID / DEPLOY_BACKUP_KIND / DEPLOY_BACKUP_PATH
        state_file = case_dir / "legacy_state.env"
        state_file.write_text(
            "DEPLOY_RESUME_PROTOCOL=2\n"
            "DEPLOY_FF_DONE=1\n"
            f"PRE_FF={v1}\n"
            f"TARGET={v2}\n"
            "PRE_FF_DALTON_REV=d040\n"
            "PRE_FF_UPSTREAM_REV=146\n"
            "DEPLOY_TARGET_HEADS=d041 146\n"
            "DEPLOY_BACKUP_STATUS=fresh\n"
            "HAD_PREEXISTING_GATEWAY_PENDING=0\n"
            "PREV_DEPLOYED_GATEWAY_TREE=\n"
            "TARGET_GATEWAY_TREE=\n"
            "PRE_FF_GATEWAY_TREE=\n"
            "DEPLOY_GATEWAY=0\n",
            encoding="utf-8",
        )
        lock_file = case_dir / "deploy.lock"
        lock_file.write_text("", encoding="utf-8")

        helper = (
            "import fcntl, json, os, subprocess, sys\n"
            "lock_file, script, args_json = sys.argv[1], sys.argv[2], sys.argv[3]\n"
            "fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "os.ftruncate(fd, 0)\n"
            "os.lseek(fd, 0, os.SEEK_SET)\n"
            "os.write(fd, f'pid={os.getpid()} started=2026-12-02T00:00:00Z\\n'.encode())\n"
            "os.dup2(fd, 9)\n"
            "os.set_inheritable(9, True)\n"
            "env = dict(os.environ)\n"
            "env['DALTON_DEPLOY_LOCK_HELD_FD'] = '9'\n"
            "env['DALTON_DEPLOY_LOCK_OWNER_PID'] = str(os.getpid())\n"
            "res = subprocess.run(['bash', script, *json.loads(args_json)], env=env, pass_fds=(9,))\n"
            "sys.exit(res.returncode)\n"
        )
        env = {
            "PATH": f"{ctx['fake_bin']}:/bin:/usr/bin",
            "HOME": str(case_dir),
            "DALTON_REPO_ROOT": str(repo),
            "DALTON_DEPLOY_LOCK_FILE": str(lock_file),
            "DALTON_DEPLOY_REEXECED": v2,
            "DALTON_DEPLOY_STATE_FILE": str(state_file),
            "DALTON_PG_BASEBACKUP_LOG": str(case_dir / "resumed-basebackup.log"),
            "DALTON_PG_BASEBACKUP_DETAIL_LOG": str(case_dir / "resumed-detail.log"),
            "DALTON_PG_INCREMENTAL_BACKUP_SCRIPT": str(incr_script),
            "DALTON_WAIT_IDLE_SCRIPT": str(ctx["wait_idle"]),
            "DALTON_ALEMBIC_QUERY_RETRY_DELAY_S": "0",
        }
        res = subprocess.run(
            [sys.executable, "-c", helper, str(lock_file), str(_DEPLOY_SCRIPT), json.dumps(["--local-build"])],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        return res, incr_trace, events_trace

    # Case A: Legacy resumed state lacks DEPLOY_BACKUP_ID -> takes physical backup BEFORE backend restart
    res_ok, trace_ok, events_ok = _run_resumed_case(tmp_path / "resumed_ok", backup_fail_rc=0)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert trace_ok.read_text(encoding="utf-8").splitlines() == ["--incremental --tag deploy"]
    assert "backup_kind=incremental, backup_id=incr-20261202-resumed-switch" in res_ok.stdout
    ev_lines_ok = events_ok.read_text(encoding="utf-8").splitlines()
    backup_idx = next(i for i, line in enumerate(ev_lines_ok) if line.startswith("backup:"))
    restart_indices = [
        i for i, line in enumerate(ev_lines_ok)
        if "restart dalton-langalpha-backend-1" in line or "compose up" in line
    ]
    assert restart_indices and backup_idx < min(restart_indices)

    # Case B: Physical backup fails on resumed deploy -> aborts before restart/migrations, no <backup_id>
    res_fail, trace_fail, events_fail = _run_resumed_case(tmp_path / "resumed_fail", backup_fail_rc=1)
    assert res_fail.returncode != 0
    assert trace_fail.read_text(encoding="utf-8").splitlines() == ["--incremental --tag deploy"]
    assert "no physical restore point ID obtained on resumed deploy" in res_fail.stderr
    assert "<backup_id>" not in res_fail.stdout
    assert "<backup_id>" not in res_fail.stderr
    ev_text_fail = events_fail.read_text(encoding="utf-8") if events_fail.exists() else ""
    assert "restart dalton-langalpha-backend-1" not in ev_text_fail
    assert "compose up" not in ev_text_fail


def test_finance_chain_pending_migrations_and_reexec_state_handoff(tmp_path: Path) -> None:
    """Finance chain is checked by no_pending_migrations/compute_migrating_deploy and handed off across re-exec."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo)]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "config", "user.email", "t@example.com"], check=True)
    subprocess.run([*git, "config", "user.name", "Test"], check=True)
    (repo / "src/dalton/migrations/versions").mkdir(parents=True)
    (repo / "migrations/versions").mkdir(parents=True)
    (repo / "src/dalton/migrations/versions/d040_base.py").write_text(
        "revision = 'd040'\ndown_revision = None\n"
    )
    (repo / "migrations/versions/146_base.py").write_text(
        "revision = '146'\ndown_revision = None\n"
    )
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "v1 no finance"], check=True)
    v1_no_fin = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()

    (repo / "src/packs/finance/migrations/versions").mkdir(parents=True)
    (repo / "src/packs/finance/migrations/versions/0001_adopt.py").write_text(
        "revision = '0001'\ndown_revision = None\n"
    )
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "v2 finance 0001"], check=True)
    v2_fin1 = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()

    (repo / "src/packs/finance/migrations/versions/0002_next.py").write_text(
        "revision = '0002'\ndown_revision = '0001'\n"
    )
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "v3 finance 0002"], check=True)
    v3_fin2 = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()

    # target_finance_migration_head returns 未建 when absent, revision when present, and validates repo HEAD
    assert _run(f'target_finance_migration_head "{v1_no_fin}"', cwd=repo).stdout.strip() == "未建"
    assert _run(f'target_finance_migration_head "{v2_fin1}"', cwd=repo).stdout.strip() == "0001"
    assert _run(f'target_finance_migration_head "{v3_fin2}"', cwd=repo).stdout.strip() == "0002"
    real_fin = _run("target_finance_migration_head HEAD", cwd=_REPO_ROOT)
    assert real_fin.returncode == 0, real_fin.stderr
    assert real_fin.stdout.strip().isdigit()

    # no_pending_migrations includes finance chain
    assert (
        _run(
            f'PRE_FF_DALTON_REV=d040 PRE_FF_UPSTREAM_REV=146 PRE_FF_FINANCE_REV=未建 no_pending_migrations "{v2_fin1}"',
            cwd=repo,
        ).returncode
        == 1
    )
    assert (
        _run(
            f'PRE_FF_DALTON_REV=d040 PRE_FF_UPSTREAM_REV=146 PRE_FF_FINANCE_REV=0001 no_pending_migrations "{v2_fin1}"',
            cwd=repo,
        ).returncode
        == 0
    )
    assert (
        _run(
            f'PRE_FF_DALTON_REV=d040 PRE_FF_UPSTREAM_REV=146 PRE_FF_FINANCE_REV=0001 no_pending_migrations "{v3_fin2}"',
            cwd=repo,
        ).returncode
        == 1
    )
    unreadable_fin = _run(
        f'PRE_FF_DALTON_REV=d040 PRE_FF_UPSTREAM_REV=146 PRE_FF_FINANCE_REV="" no_pending_migrations "{v2_fin1}"',
        cwd=repo,
    )
    assert unreadable_fin.returncode == 1
    assert "unreadable" in unreadable_fin.stderr

    # compute_migrating_deploy reflects finance chain differences
    res_mig = _run(
        f'PRE_FF_DALTON_REV=d040 PRE_FF_UPSTREAM_REV=146 PRE_FF_FINANCE_REV=0001 compute_migrating_deploy "{v3_fin2}" && printf "%s" "$MIGRATING_DEPLOY"',
        cwd=repo,
    )
    assert res_mig.returncode == 0 and res_mig.stdout == "1"
    res_same = _run(
        f'PRE_FF_DALTON_REV=d040 PRE_FF_UPSTREAM_REV=146 PRE_FF_FINANCE_REV=0002 compute_migrating_deploy "{v3_fin2}" && printf "%s" "$MIGRATING_DEPLOY"',
        cwd=repo,
    )
    assert res_same.returncode == 0 and res_same.stdout == "0"

    # Re-exec state write/load preserves PRE_FF_FINANCE_REV (both 0001 and 未建)
    for fin_val in ("0001", "未建"):
        state_path = tmp_path / f"reexec_{fin_val}.state"
        rw = _run(
            f'DEPLOY_FF_DONE=1 PRE_FF="{v1_no_fin}" TARGET="{v2_fin1}" '
            f'PRE_FF_DALTON_REV=d040 PRE_FF_UPSTREAM_REV=146 PRE_FF_FINANCE_REV="{fin_val}" '
            f'DEPLOY_TARGET_HEADS="d040 146" _write_deploy_reexec_state "{state_path}" && '
            f'PRE_FF_FINANCE_REV="" && _load_deploy_reexec_state "{state_path}" && '
            f'printf "%s" "$PRE_FF_FINANCE_REV"',
            cwd=repo,
        )
        assert rw.returncode == 0, rw.stderr
        assert rw.stdout == fin_val
        assert f"PRE_FF_FINANCE_REV={fin_val}" in state_path.read_text(encoding="utf-8")

