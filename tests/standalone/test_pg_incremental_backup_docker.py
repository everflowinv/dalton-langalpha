"""Real PostgreSQL 18 Docker integration test invoking the actual backup/restore shell entrypoints.

Spins up an ephemeral PostgreSQL 18 container, enables ``summarize_wal`` online
(each ``ALTER SYSTEM`` in its own ``psql -c``), writes Phase 1 data -> runs
``scripts/standalone/pg_incremental_backup.sh --full`` -> writes Phase 2 data ->
runs ``scripts/standalone/pg_incremental_backup.sh --incremental --tag deploy`` ->
writes Phase 3 data -> runs ``scripts/standalone/pg_incremental_restore.sh``
and verifies the restored database stops at the exact incremental backup point
(Phase 1 + Phase 2 present, Phase 3 absent), plus verifies ``--cleanup`` removes
all created temporary resources.

Requires a reachable Docker daemon with PostgreSQL 18 image (`dalton-postgres:18-pgvector`
or `postgres:18`). Run on the host with:
    pytest -o addopts="" -m provider_docker tests/standalone/test_pg_incremental_backup_docker.py -v
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
INCR_LIB_PATH = REPO_ROOT / "scripts" / "standalone" / "pg_incremental_lib.py"
BACKUP_SH = REPO_ROOT / "scripts" / "standalone" / "pg_incremental_backup.sh"
RESTORE_SH = REPO_ROOT / "scripts" / "standalone" / "pg_incremental_restore.sh"


def _load_pg_lib() -> Any:
    spec = importlib.util.spec_from_file_location("pg_incremental_lib_docker_test", INCR_LIB_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pg_incremental_lib_docker_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        res = subprocess.run(["docker", "info"], capture_output=True, text=True, timeout=10, check=False)
        return res.returncode == 0
    except Exception:
        return False


def _pick_pg18_image() -> str:
    for img in ("dalton-postgres:18-pgvector", "postgres:18"):
        res = subprocess.run(["docker", "image", "inspect", img], capture_output=True, text=True, check=False)
        if res.returncode == 0:
            return img
    return "postgres:18"


def _psql(container: str, sql: str, *, password: str = "testpass") -> str:
    res = subprocess.run(
        [
            "docker",
            "exec",
            "-e",
            "PGPASSWORD",
            container,
            "psql",
            "-h",
            "127.0.0.1",
            "-p",
            "5432",
            "-U",
            "postgres",
            "-d",
            "postgres",
            "-X",
            "-v",
            "ON_ERROR_STOP=1",
            "-Atc",
            sql,
        ],
        env={**dict(os.environ), "PGPASSWORD": password},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"psql failed on {container}: {res.stderr.strip() or res.stdout.strip()}")
    return res.stdout.strip()


def _wait_tcp_ready(host: str, port: int, timeout_s: float = 90.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1.5):
                return True
        except OSError:
            time.sleep(0.5)
    return False


@pytest.mark.integration
@pytest.mark.provider_docker
def test_real_postgres18_full_plus_incremental_backup_and_restore(tmp_path: Path) -> None:
    if not _docker_available():
        pytest.skip("Docker daemon is unavailable in this environment")

    pg_lib = _load_pg_lib()
    image = _pick_pg18_image()
    run_id = secrets.token_hex(4)
    src_container = f"dalton-pg-incr-src-{run_id}"
    restore_container = f"dalton-pg-incr-dst-{run_id}"
    restore_cleanup_container = f"dalton-pg-incr-clean-{run_id}"
    pg_password = f"pgtest-{run_id}"

    # Ensure work dir is bind-mountable by Docker (on macOS Colima, /var/folders may not be mounted).
    work_root = tmp_path / f"pg-incr-{run_id}"
    work_root.mkdir(parents=True, exist_ok=True)
    cleanup_home_dir: Path | None = None
    if not pg_lib.probe_docker_bind_mount(work_root, docker_image=image):
        alt_root = Path.home() / ".cache" / f"dalton-pg-incr-test-{run_id}"
        alt_root.mkdir(parents=True, exist_ok=True)
        if pg_lib.probe_docker_bind_mount(alt_root, docker_image=image):
            work_root = alt_root
            cleanup_home_dir = alt_root

    base_dir = work_root / "pg-base"
    restore_root = work_root / "pg-restore"
    restore_temp_volume: str | None = None
    sh_env = {**dict(os.environ), "PGPASSWORD": pg_password}

    try:
        start = subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                src_container,
                "-p",
                "127.0.0.1::5432",
                "-e",
                f"POSTGRES_PASSWORD={pg_password}",
                "-e",
                "PGDATA=/var/lib/postgresql/data",
                image,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert start.returncode == 0, f"Failed to start postgres:18 container: {start.stderr}"

        port_res = subprocess.run(
            ["docker", "port", src_container, "5432/tcp"],
            capture_output=True,
            text=True,
            check=False,
        )
        host_port = 5432
        if port_res.returncode == 0 and ":" in port_res.stdout:
            host_port = int(port_res.stdout.strip().splitlines()[0].rsplit(":", 1)[1])

        # Wait on TCP (formal PostgreSQL instance only listens on TCP after initdb completes).
        assert _wait_tcp_ready("127.0.0.1", host_port, timeout_s=90.0), "Source postgres TCP port did not open"
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                if _psql(src_container, "SELECT 1;", password=pg_password) == "1":
                    break
            except Exception:
                time.sleep(1.0)
        else:
            raise AssertionError("Source postgres:18 formal instance did not accept SQL in time")

        # 1. Enable summarize_wal + wal_summary_keep_time online (each ALTER SYSTEM in its own psql call)
        for stmt in (
            "ALTER SYSTEM SET summarize_wal = on",
            "ALTER SYSTEM SET wal_summary_keep_time = '14d'",
            "SELECT pg_reload_conf()",
        ):
            _psql(src_container, stmt, password=pg_password)

        param_deadline = time.monotonic() + 15
        while time.monotonic() < param_deadline:
            if _psql(src_container, "SHOW summarize_wal;", password=pg_password) == "on":
                break
            time.sleep(0.5)
        assert _psql(src_container, "SHOW summarize_wal;", password=pg_password) == "on"
        assert _psql(src_container, "SHOW archive_mode;", password=pg_password) == "off"

        # 2. Write Phase 1 data
        _psql(
            src_container,
            "CREATE TABLE public.drill_items (id INT PRIMARY KEY, phase TEXT NOT NULL, note TEXT NOT NULL); "
            "INSERT INTO public.drill_items VALUES "
            "(1, 'full', 'row-1-initial'), "
            "(2, 'full', 'row-2-initial');",
            password=pg_password,
        )

        # 3. Take FULL physical backup via the real shell entrypoint (pg_basebackup triggers its own checkpoint)
        full_proc = subprocess.run(
            [
                "bash",
                str(BACKUP_SH),
                "--work-dir",
                str(work_root),
                "--backup-dir",
                str(base_dir),
                "--pg-container",
                src_container,
                "--pg-port",
                str(host_port),
                "--docker-image",
                image,
                "--full",
                "--tag",
                "docker-test",
                "--min-free-gb",
                "0.1",
            ],
            env=sh_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert full_proc.returncode == 0, f"full backup entrypoint failed: {full_proc.stdout}\n{full_proc.stderr}"
        m_full = re.search(r"\bid=(\S+)", full_proc.stdout)
        assert m_full is not None and "kind=full" in full_proc.stdout and "verified=true" in full_proc.stdout
        full_id = m_full.group(1)

        # Confirm WAL summaries appeared after full backup checkpoint
        sum_deadline = time.monotonic() + 30
        while time.monotonic() < sum_deadline:
            cnt = int(_psql(src_container, "SELECT count(*) FROM pg_available_wal_summaries();", password=pg_password))
            if cnt >= 1:
                break
            time.sleep(1.0)
        assert int(_psql(src_container, "SELECT count(*) FROM pg_available_wal_summaries();", password=pg_password)) >= 1

        # 4. Write Phase 2 data (between full and incremental)
        _psql(
            src_container,
            "UPDATE public.drill_items SET note = 'row-1-updated-in-incr' WHERE id = 1; "
            "INSERT INTO public.drill_items VALUES "
            "(3, 'incr', 'row-3-incr'), "
            "(4, 'incr', 'row-4-incr');",
            password=pg_password,
        )

        # 5. Take INCREMENTAL physical backup via the real shell entrypoint
        incr_proc = subprocess.run(
            [
                "bash",
                str(BACKUP_SH),
                "--work-dir",
                str(work_root),
                "--backup-dir",
                str(base_dir),
                "--pg-container",
                src_container,
                "--pg-port",
                str(host_port),
                "--docker-image",
                image,
                "--incremental",
                "--tag",
                "deploy",
                "--min-free-gb",
                "0.1",
            ],
            env=sh_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert incr_proc.returncode == 0, f"incremental backup entrypoint failed: {incr_proc.stdout}\n{incr_proc.stderr}"
        m_incr = re.search(r"\bid=(\S+)", incr_proc.stdout)
        assert m_incr is not None and "kind=incremental" in incr_proc.stdout and "tag=deploy" in incr_proc.stdout
        incr_id = m_incr.group(1)

        # 6. Write Phase 3 data AFTER incremental backup (must NOT appear in restored DB)
        _psql(
            src_container,
            "INSERT INTO public.drill_items VALUES "
            "(5, 'after_incr', 'row-5-must-not-appear'), "
            "(6, 'after_incr', 'row-6-must-not-appear');",
            password=pg_password,
        )
        assert int(_psql(src_container, "SELECT count(*) FROM public.drill_items;", password=pg_password)) == 6

        # 7. Restore full + incremental via the real restore shell entrypoint and verify exact data state
        rest_proc = subprocess.run(
            [
                "bash",
                str(RESTORE_SH),
                "--work-dir",
                str(work_root),
                "--backup-dir",
                str(base_dir),
                "--restore-root",
                str(restore_root),
                "--target",
                incr_id,
                "--container-name",
                restore_container,
                "--source-pg-container",
                src_container,
                "--docker-image",
                image,
                "--ready-timeout",
                "120",
                "--json",
            ],
            env=sh_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert rest_proc.returncode == 0, f"restore entrypoint failed: {rest_proc.stdout}\n{rest_proc.stderr}"
        restored = json.loads(rest_proc.stdout)
        restore_temp_volume = restored.get("temp_volume")
        assert restored["chain"] == [full_id, incr_id]
        assert {"table": "drill_items", "row_count": 4} in restored["tables"]

        restored_rows = _psql(
            restore_container,
            "SELECT id || ':' || phase || ':' || note FROM public.drill_items ORDER BY id;",
            password=pg_password,
        ).splitlines()
        assert restored_rows == [
            "1:full:row-1-updated-in-incr",
            "2:full:row-2-initial",
            "3:incr:row-3-incr",
            "4:incr:row-4-incr",
        ]

        # 8. Also test default text output + --cleanup through the restore entrypoint
        clean_proc = subprocess.run(
            [
                "bash",
                str(RESTORE_SH),
                "--work-dir",
                str(work_root),
                "--backup-dir",
                str(base_dir),
                "--restore-root",
                str(restore_root),
                "--target",
                incr_id,
                "--container-name",
                restore_cleanup_container,
                "--source-pg-container",
                src_container,
                "--docker-image",
                image,
                "--ready-timeout",
                "120",
                "--cleanup",
            ],
            env=sh_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert clean_proc.returncode == 0, f"restore --cleanup failed: {clean_proc.stdout}\n{clean_proc.stderr}"
        assert "Restore OK:" in clean_proc.stdout
        assert "drill_items" in clean_proc.stdout
        assert "combined_dir: removed" in clean_proc.stdout
        assert "container: removed" in clean_proc.stdout
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", restore_cleanup_container], capture_output=True, check=False)
        subprocess.run(["docker", "rm", "-f", "-v", restore_container], capture_output=True, check=False)
        subprocess.run(["docker", "rm", "-f", "-v", src_container], capture_output=True, check=False)
        if restore_temp_volume:
            subprocess.run(["docker", "volume", "rm", "-f", restore_temp_volume], capture_output=True, check=False)
        if work_root.exists():
            subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "-v",
                    f"{work_root.parent.resolve()}:/cleanup_parent",
                    "--entrypoint",
                    "rm",
                    image,
                    "-rf",
                    f"/cleanup_parent/{work_root.name}",
                ],
                capture_output=True,
                check=False,
            )
            shutil.rmtree(work_root, ignore_errors=True)
        if cleanup_home_dir is not None and cleanup_home_dir.exists():
            shutil.rmtree(cleanup_home_dir, ignore_errors=True)
