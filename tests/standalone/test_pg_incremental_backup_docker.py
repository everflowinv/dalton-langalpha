"""Real PostgreSQL 18 Docker integration test for incremental physical backup & restore.

Spins up an ephemeral PostgreSQL 18 container, enables ``summarize_wal`` online,
writes Phase 1 data -> takes full backup -> writes Phase 2 data -> takes
incremental backup -> writes Phase 3 data -> restores ``full + incremental``
into a brand-new temporary container and asserts the restored database stops at
the exact incremental backup point (Phase 1 + Phase 2 present, Phase 3 absent).

Requires a reachable Docker daemon with PostgreSQL 18 image (`dalton-postgres:18-pgvector`
or `postgres:18`). Run on the host with:
    pytest -o addopts="" -m provider_docker tests/standalone/test_pg_incremental_backup_docker.py -v
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
INCR_LIB_PATH = REPO_ROOT / "scripts" / "standalone" / "pg_incremental_lib.py"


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
    restore_dir = work_root / "restored-pgdata"
    restore_temp_volume: str | None = None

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

        # Discover assigned host port (for host-mode fallback if needed)
        port_res = subprocess.run(
            ["docker", "port", src_container, "5432/tcp"],
            capture_output=True,
            text=True,
            check=False,
        )
        host_port = 5432
        if port_res.returncode == 0 and ":" in port_res.stdout:
            host_port = int(port_res.stdout.strip().splitlines()[0].rsplit(":", 1)[1])

        # Wait for source PostgreSQL 18 to accept SQL
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            try:
                if _psql(src_container, "SELECT 1;", password=pg_password) == "1":
                    break
            except Exception:
                time.sleep(1.0)
        else:
            raise AssertionError("Source postgres:18 container did not become ready in time")

        # 1. Enable summarize_wal + wal_summary_keep_time online (no restart)
        # ALTER SYSTEM cannot run inside a transaction block, so each statement
        # goes in its own psql call (same as the runbook).
        for stmt in (
            "ALTER SYSTEM SET summarize_wal = on",
            "ALTER SYSTEM SET wal_summary_keep_time = '14d'",
            "SELECT pg_reload_conf()",
        ):
            _psql(src_container, stmt, password=pg_password)
        assert _psql(src_container, "SHOW summarize_wal;", password=pg_password) == "on"
        assert _psql(src_container, "SHOW archive_mode;", password=pg_password) == "off"

        # 2. Write Phase 1 data and wait for WAL summaries to appear
        _psql(
            src_container,
            "CREATE TABLE public.drill_items (id INT PRIMARY KEY, phase TEXT NOT NULL, note TEXT NOT NULL); "
            "INSERT INTO public.drill_items VALUES "
            "(1, 'full', 'row-1-initial'), "
            "(2, 'full', 'row-2-initial'); "
            "CHECKPOINT;",
            password=pg_password,
        )
        sum_deadline = time.monotonic() + 30
        while time.monotonic() < sum_deadline:
            cnt = int(_psql(src_container, "SELECT count(*) FROM pg_available_wal_summaries();", password=pg_password))
            if cnt >= 1:
                break
            _psql(src_container, "CHECKPOINT;", password=pg_password)
            time.sleep(1.0)
        assert int(_psql(src_container, "SELECT count(*) FROM pg_available_wal_summaries();", password=pg_password)) >= 1

        # 3. Take FULL physical backup
        full_res = pg_lib.run_backup(
            base_dir=base_dir,
            pg_container=src_container,
            mode="full",
            tag="docker-test",
            min_free_gb=0.1,
            pg_port=host_port,
            pg_password=pg_password,
            docker_image=image,
        )
        assert full_res["kind"] == "full"
        assert full_res["verified"] is True

        # 4. Write Phase 2 data (between full and incremental)
        _psql(
            src_container,
            "UPDATE public.drill_items SET note = 'row-1-updated-in-incr' WHERE id = 1; "
            "INSERT INTO public.drill_items VALUES "
            "(3, 'incr', 'row-3-incr'), "
            "(4, 'incr', 'row-4-incr'); "
            "CHECKPOINT;",
            password=pg_password,
        )

        # 5. Take INCREMENTAL physical backup
        incr_res = pg_lib.run_backup(
            base_dir=base_dir,
            pg_container=src_container,
            mode="incremental",
            tag="deploy",
            min_free_gb=0.1,
            pg_port=host_port,
            pg_password=pg_password,
            docker_image=image,
        )
        assert incr_res["kind"] == "incremental"
        assert incr_res["tag"] == "deploy"
        assert incr_res["verified"] is True
        assert incr_res["parent_id"] == full_res["backup_id"]

        # 6. Write Phase 3 data AFTER incremental backup (must NOT appear in restored DB)
        _psql(
            src_container,
            "INSERT INTO public.drill_items VALUES "
            "(5, 'after_incr', 'row-5-must-not-appear'), "
            "(6, 'after_incr', 'row-6-must-not-appear'); "
            "CHECKPOINT;",
            password=pg_password,
        )
        assert int(_psql(src_container, "SELECT count(*) FROM public.drill_items;", password=pg_password)) == 6

        # 7. Restore full + incremental into a brand-new temporary container and verify exact state
        restored = pg_lib.run_restore(
            base_dir=base_dir,
            output_dir=restore_dir,
            target_id=incr_res["backup_id"],
            container_name=restore_container,
            docker_image=image,
            source_pg_container=src_container,
            pg_password=pg_password,
            ready_timeout_s=120,
            cleanup=False,
        )
        restore_temp_volume = restored.get("temp_volume")
        assert restored["chain"] == [full_res["backup_id"], incr_res["backup_id"]]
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
    finally:
        subprocess.run(["docker", "rm", "-f", restore_container], capture_output=True, check=False)
        subprocess.run(["docker", "rm", "-f", src_container], capture_output=True, check=False)
        if restore_temp_volume:
            subprocess.run(["docker", "volume", "rm", "-f", restore_temp_volume], capture_output=True, check=False)
        # Clean container-owned files under work_root so host rmtree succeeds on Linux as well.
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
