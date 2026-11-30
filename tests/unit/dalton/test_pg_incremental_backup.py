"""Unit tests for PostgreSQL 18 incremental physical backup, restore safety, retention, entrypoints, and ops alerting."""

from __future__ import annotations

from collections import namedtuple
import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
from typing import Any
from unittest.mock import create_autospec

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
INCR_LIB_PATH = REPO_ROOT / "scripts" / "standalone" / "pg_incremental_lib.py"
OPS_EXPORTER_PATH = REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "export_ops_status.py"
STANDALONE_BACKUP_SH = REPO_ROOT / "scripts" / "standalone" / "pg_incremental_backup.sh"
STANDALONE_RESTORE_SH = REPO_ROOT / "scripts" / "standalone" / "pg_incremental_restore.sh"
PROD_BACKUP_SH = REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "pg_incremental_backup.sh"
PROD_RESTORE_SH = REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "pg_incremental_restore.sh"
PLIST_TEMPLATE_PATH = (
    REPO_ROOT
    / "scripts"
    / "dalton"
    / "ops"
    / "prod"
    / "launchd"
    / "com.dalton.pg-basebackup.plist.template"
)
OLD_PG_BACKUP_PLIST_PATH = (
    REPO_ROOT
    / "scripts"
    / "dalton"
    / "ops"
    / "prod"
    / "launchd"
    / "com.dalton.pg-backup.plist.template"
)


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


pg_lib = _load_module("pg_incremental_lib_under_test", INCR_LIB_PATH)
ops_mod = _load_module("export_ops_status_pg_incr_test", OPS_EXPORTER_PATH)

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


def _make_record(
    base_dir: Path,
    *,
    backup_id: str,
    kind: str,
    completed_at: dt.datetime,
    chain_full_id: str | None = None,
    parent_id: str | None = None,
    tag: str = "scheduled",
    size_bytes: int = 1024 * 1024,
    verified: bool = True,
    system_identifier: str = "7440000000000000001",
    create_files: bool = True,
    create_manifest: bool = True,
) -> Any:
    bdir = base_dir / backup_id
    manifest = bdir / "backup_manifest"
    if create_files:
        bdir.mkdir(parents=True, exist_ok=True)
        if create_manifest:
            manifest.write_text(
                json.dumps(
                    {
                        "PostgreSQL-Backup-Manifest-Version": 2,
                        "System-Identifier": int(system_identifier) if system_identifier.isdigit() else 1,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
    ts_iso = completed_at.astimezone(dt.timezone.utc).isoformat(timespec="seconds")
    rec = pg_lib.BackupRecord(
        backup_id=backup_id,
        kind=kind,
        tag=tag,
        chain_full_id=chain_full_id or (backup_id if kind == "full" else ""),
        parent_id=parent_id,
        created_at=ts_iso,
        completed_at=ts_iso,
        size_bytes=size_bytes,
        human_size=pg_lib.format_human_bytes(size_bytes),
        verified=verified,
        verified_at=ts_iso if verified else None,
        backup_path=str(bdir),
        manifest_path=str(manifest),
        system_identifier=system_identifier,
    )
    meta_dir = base_dir / pg_lib.META_DIRNAME
    meta_dir.mkdir(parents=True, exist_ok=True)
    pg_lib.atomic_write_json(meta_dir / f"{backup_id}.json", rec.to_dict())
    return rec


def _find_mount_root(path: Path) -> Path:
    cur = path.resolve()
    while not os.path.ismount(cur) and cur != cur.parent:
        cur = cur.parent
    return cur


# ---------------------------------------------------------------------------
# 1. Full vs Incremental Decision & Full-Chain Integrity Validation
# ---------------------------------------------------------------------------


def test_decide_backup_kind_auto_weekly_full_and_daily_incremental_chain(tmp_path: Path) -> None:
    utc = dt.timezone.utc
    mon = dt.datetime(2026, 11, 30, 9, 30, 0, tzinfo=utc)

    d0 = pg_lib.decide_backup_kind([], base_dir=tmp_path, mode="auto", now=mon, tz=utc)
    assert d0.kind == "full"
    assert d0.reason == "no_verified_full_this_week"

    r_full = _make_record(tmp_path, backup_id="full-20261130-093000Z", kind="full", completed_at=mon)
    tue = mon + dt.timedelta(days=1)
    d1 = pg_lib.decide_backup_kind([r_full], base_dir=tmp_path, mode="auto", now=tue, tz=utc)
    assert d1.kind == "incremental"
    assert d1.parent is not None and d1.parent.backup_id == r_full.backup_id
    assert d1.chain_full_id == r_full.backup_id

    r_inc1 = _make_record(
        tmp_path,
        backup_id="incr-20261201-093000Z",
        kind="incremental",
        completed_at=tue,
        chain_full_id=r_full.backup_id,
        parent_id=r_full.backup_id,
    )
    wed = mon + dt.timedelta(days=2)
    d2 = pg_lib.decide_backup_kind([r_full, r_inc1], base_dir=tmp_path, mode="auto", now=wed, tz=utc)
    assert d2.kind == "incremental"
    assert d2.parent is not None and d2.parent.backup_id == r_inc1.backup_id

    # Next ISO week -> weekly full
    next_mon = mon + dt.timedelta(days=7)
    d3 = pg_lib.decide_backup_kind([r_full, r_inc1], base_dir=tmp_path, mode="auto", now=next_mon, tz=utc)
    assert d3.kind == "full"
    assert d3.reason == "no_verified_full_this_week"


def test_decide_backup_kind_detects_missing_middle_link_in_chain(tmp_path: Path) -> None:
    utc = dt.timezone.utc
    mon = dt.datetime(2026, 11, 30, 9, 30, 0, tzinfo=utc)
    r_full = _make_record(tmp_path, backup_id="full-1", kind="full", completed_at=mon)
    r_inc1 = _make_record(
        tmp_path,
        backup_id="incr-1",
        kind="incremental",
        completed_at=mon + dt.timedelta(days=1),
        chain_full_id="full-1",
        parent_id="full-1",
    )
    r_inc2 = _make_record(
        tmp_path,
        backup_id="incr-2",
        kind="incremental",
        completed_at=mon + dt.timedelta(days=2),
        chain_full_id="full-1",
        parent_id="incr-1",
    )

    # Delete the MIDDLE incremental's backup_manifest while full-1 and incr-2 remain intact!
    (tmp_path / "incr-1" / "backup_manifest").unlink()

    records = [r_full, r_inc1, r_inc2]
    # Auto mode must detect the broken chain and fall back to full
    d_auto = pg_lib.decide_backup_kind(
        records, base_dir=tmp_path, mode="auto", now=mon + dt.timedelta(days=3), tz=utc
    )
    assert d_auto.kind == "full"
    assert d_auto.reason == "chain_broken_fallback_full"

    # Forced --incremental must fail loudly and instruct to run --full next
    with pytest.raises(pg_lib.BackupChainError, match="下一次改做全量"):
        pg_lib.decide_backup_kind(
            records, base_dir=tmp_path, mode="incremental", now=mon + dt.timedelta(days=3), tz=utc
        )

    # Restore chain resolution must also reject the broken chain
    with pytest.raises(pg_lib.BackupChainError, match="incr-1"):
        pg_lib.resolve_restore_chain(records, base_dir=tmp_path, target_id="incr-2")


# ---------------------------------------------------------------------------
# 2. Child-First Retention Pruning
# ---------------------------------------------------------------------------


def test_select_and_prune_backups_child_first_and_4_week_retention(tmp_path: Path) -> None:
    utc = dt.timezone.utc
    now = dt.datetime(2026, 12, 28, 10, 0, 0, tzinfo=utc)

    for age in (35, 28, 21, 14, 7, 0):
        ts = now - dt.timedelta(days=age)
        fid = f"full-age-{age:02d}d"
        _make_record(tmp_path, backup_id=fid, kind="full", completed_at=ts)
        inc1 = _make_record(
            tmp_path,
            backup_id=f"incr-age-{age:02d}d-1",
            kind="incremental",
            completed_at=ts + dt.timedelta(days=1),
            chain_full_id=fid,
            parent_id=fid,
        )
        _make_record(
            tmp_path,
            backup_id=f"incr-age-{age:02d}d-2",
            kind="incremental",
            completed_at=ts + dt.timedelta(days=2),
            chain_full_id=fid,
            parent_id=inc1.backup_id,
        )

    records = pg_lib.load_backup_records(tmp_path)
    plan = pg_lib.select_backups_to_prune(records, retain_full_weeks=4, now=now)

    assert set(plan.kept_full_ids) == {"full-age-21d", "full-age-14d", "full-age-07d", "full-age-00d"}
    assert set(plan.pruned_full_ids) == {"full-age-35d", "full-age-28d"}
    # Child-first invariant: deeper child incr-*-2 MUST be deleted before incr-*-1, and both before full-*!
    assert plan.prune_ids.index("incr-age-35d-2") < plan.prune_ids.index("incr-age-35d-1")
    assert plan.prune_ids.index("incr-age-35d-1") < plan.prune_ids.index("full-age-35d")
    assert plan.prune_ids.index("incr-age-28d-2") < plan.prune_ids.index("incr-age-28d-1")
    assert plan.prune_ids.index("incr-age-28d-1") < plan.prune_ids.index("full-age-28d")

    stats = pg_lib.prune_expired_backups(tmp_path, retain_full_weeks=4, now=now)
    assert stats["pruned_count"] == 6
    assert stats["kept_count"] == 12


def test_safe_child_path_rejects_traversal(tmp_path: Path) -> None:
    with pytest.raises(pg_lib.BackupChainError, match="Unsafe backup_id"):
        pg_lib.safe_child_path(tmp_path, "../escape")
    with pytest.raises(pg_lib.BackupChainError, match="Unsafe backup_id"):
        pg_lib.safe_child_path(tmp_path, "sub/dir")


# ---------------------------------------------------------------------------
# 3. Restore Safety Guards: Isolated Restore Root, Mount Sources, Exclusive Temp Volume, Cleanup Verification
# ---------------------------------------------------------------------------


def test_validate_restore_targets_refuses_prod_mounts_subpaths_and_containers(tmp_path: Path) -> None:
    base_dir = tmp_path / "pg-base"
    base_dir.mkdir()
    restore_root = tmp_path / "pg-restore"
    prod_vol_path = tmp_path / "docker-volumes" / "langalpha-postgresql-data" / "_data"
    prod_bind_path = tmp_path / "prod-bind-pgdata"

    # Production container name rejected
    with pytest.raises(pg_lib.RestoreSafetyError, match="生产容器"):
        pg_lib.validate_restore_targets(
            restore_root=restore_root,
            output_dir=restore_root / "restore-1",
            container_name="dalton-langalpha-postgres-1",
            base_dir=base_dir,
        )

    # Production volume name rejected
    with pytest.raises(pg_lib.RestoreSafetyError, match="生产数据卷"):
        pg_lib.validate_restore_targets(
            restore_root=restore_root,
            output_dir=restore_root / "restore-1",
            container_name="dalton-pg-restore-safe",
            volume_name="dalton-langalpha_langalpha-postgresql-data",
            base_dir=base_dir,
        )

    # Subpath inside a production volume mountpoint rejected
    with pytest.raises(pg_lib.RestoreSafetyError, match="生产数据卷或生产容器挂载路径"):
        pg_lib.validate_restore_targets(
            restore_root=prod_vol_path / "sub",
            output_dir=prod_vol_path / "sub" / "restore-1",
            container_name="dalton-pg-restore-safe",
            base_dir=base_dir,
            forbidden_mount_paths=[prod_vol_path, prod_bind_path],
        )

    # Subpath inside a production bind mount source rejected
    with pytest.raises(pg_lib.RestoreSafetyError, match="生产数据卷或生产容器挂载路径"):
        pg_lib.validate_restore_targets(
            restore_root=prod_bind_path,
            output_dir=prod_bind_path / "restore-1",
            container_name="dalton-pg-restore-safe",
            base_dir=base_dir,
            forbidden_mount_paths=[prod_vol_path, prod_bind_path],
        )

    # Output dir outside restore_root rejected
    with pytest.raises(pg_lib.RestoreSafetyError, match="隔离恢复根目录"):
        pg_lib.validate_restore_targets(
            restore_root=restore_root,
            output_dir=tmp_path / "other-dir",
            container_name="dalton-pg-restore-safe",
            base_dir=base_dir,
        )

    # Clean isolated target passes without creating any directory
    pg_lib.validate_restore_targets(
        restore_root=restore_root,
        output_dir=restore_root / "restore-safe-1",
        container_name="dalton-pg-restore-safe",
        volume_name="dalton-pg-restore-vol-safe",
        base_dir=base_dir,
        forbidden_mount_paths=[prod_vol_path, prod_bind_path],
    )
    assert not restore_root.exists()


def test_create_exclusive_temp_volume_rejects_preexisting_volume_race() -> None:
    def _fake_run_existing(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "volume", "create"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="colliding-vol\n", stderr="")
        if cmd[:3] == ["docker", "volume", "inspect"]:
            # Pre-existing volume lacks our per-run token label!
            return subprocess.CompletedProcess(cmd, 0, stdout="\n", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    mock_run = create_autospec(subprocess.run, side_effect=_fake_run_existing)
    with pytest.raises(pg_lib.RestoreSafetyError, match="已存在"):
        pg_lib.create_exclusive_temp_volume("colliding-vol", run_token="tok-123", run_fn=mock_run)


def test_run_restore_checks_space_and_verifies_cleanup_results(tmp_path: Path) -> None:
    base_dir = tmp_path / "pg-base"
    restore_root = tmp_path / "pg-restore"
    _make_record(
        base_dir,
        backup_id="full-1",
        kind="full",
        completed_at=dt.datetime(2026, 11, 30, 9, 30, 0, tzinfo=dt.timezone.utc),
        size_bytes=10 * 1024**3,
    )

    # 1) Insufficient space on restore_root (< 10G * 1.2 = 12G) -> fails BEFORE creating restore_root!
    def _fake_run_inspect(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "ps", "-a"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="dalton-langalpha-postgres-1\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="volume|langalpha-postgresql-data|/var/lib/docker/vol\n", stderr="")
        if cmd[:3] == ["docker", "volume", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="/var/lib/docker/vol\n", stderr="")
        raise AssertionError(f"Unexpected cmd during preflight: {cmd}")

    mock_run_preflight = create_autospec(subprocess.run, side_effect=_fake_run_inspect)
    mock_usage_low = create_autospec(
        shutil.disk_usage,
        return_value=_DiskUsage(total=20 * 1024**3, used=15 * 1024**3, free=5 * 1024**3),
    )
    with pytest.raises(pg_lib.InsufficientSpaceError, match="剩余空间不足"):
        pg_lib.run_restore(
            base_dir=base_dir,
            restore_root=restore_root,
            cleanup=True,
            run_fn=mock_run_preflight,
            disk_usage_fn=mock_usage_low,
        )
    assert not restore_root.exists()

    # 2) Full mocked restore with --cleanup where docker rm fails -> cleaned_up must be False!
    def _fake_run_cleanup_fail(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "ps", "-a"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["docker", "volume", "inspect"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if "test -f /probe/" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_combinebackup" in cmd:
            assert "--user" in cmd
            o_idx = cmd.index("-o")
            sub_name = cmd[o_idx + 1].removeprefix("/restore_root/")
            out_p = restore_root / sub_name
            out_p.mkdir(parents=True, exist_ok=True)
            (out_p / "PG_VERSION").write_text("18\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_verifybackup" in cmd:
            assert "--user" in cmd
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")
        if cmd[:2] == ["docker", "create"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="cid-abc123456\n", stderr="")
        if cmd[:2] == ["docker", "start"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="cid-abc123456\n", stderr="")
        if cmd[:3] == ["docker", "inspect", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if cmd[:2] == ["docker", "exec"]:
            sql = cmd[-1]
            if "pg_is_in_recovery" in sql:
                return subprocess.CompletedProcess(cmd, 0, stdout="ready|1\n", stderr="")
            if "FROM pg_class" in sql:
                return subprocess.CompletedProcess(cmd, 0, stdout="users\n", stderr="")
            if "SELECT count(*)" in sql:
                return subprocess.CompletedProcess(cmd, 0, stdout="42\n", stderr="")
        if cmd[:3] == ["docker", "rm", "-f"]:
            assert cmd[3] == "cid-abc123456"
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="permission denied")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    mock_run_cf = create_autospec(subprocess.run, side_effect=_fake_run_cleanup_fail)
    mock_usage_ok = create_autospec(
        shutil.disk_usage,
        return_value=_DiskUsage(total=500 * 1024**3, used=10 * 1024**3, free=490 * 1024**3),
    )
    res = pg_lib.run_restore(
        base_dir=base_dir,
        restore_root=restore_root,
        cleanup=True,
        run_fn=mock_run_cf,
        disk_usage_fn=mock_usage_ok,
    )
    assert res["container_id"] == "cid-abc123456"
    assert res["cleaned_up"] is False
    assert res["cleanup_results"]["container"]["removed"] is False
    assert res["cleanup_results"]["combined_dir"]["removed"] is True
    assert not Path(res["combined_dir"]).exists()


# ---------------------------------------------------------------------------
# 4. Backup System Identifier Check, --user uid:gid Ownership & Failure Handling
# ---------------------------------------------------------------------------


def test_run_backup_checks_system_identifier_and_uses_host_uid_gid(tmp_path: Path) -> None:
    base_dir = tmp_path / "pg-base"
    expected_uid_gid = f"{os.getuid()}:{os.getgid()}"
    mock_usage = create_autospec(
        shutil.disk_usage,
        return_value=_DiskUsage(total=500 * 1024**3, used=10 * 1024**3, free=490 * 1024**3),
    )

    def _fake_run_full(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "inspect", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="dalton-postgres:18-pgvector\n", stderr="")
        if cmd[:2] == ["docker", "exec"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="on|180006|104857600|7440000000000000001\n", stderr="")
        if "test -f /probe/" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_basebackup" in cmd:
            assert "--user" in cmd and cmd[cmd.index("--user") + 1] == expected_uid_gid
            d_idx = cmd.index("-D")
            stage_path = base_dir / cmd[d_idx + 1].removeprefix("/backups/")
            stage_path.mkdir(parents=True, exist_ok=True)
            (stage_path / "PG_VERSION").write_text("18\n", encoding="utf-8")
            (stage_path / "backup_manifest").write_text(
                json.dumps({"PostgreSQL-Backup-Manifest-Version": 2, "System-Identifier": 7440000000000000001}) + "\n",
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_verifybackup" in cmd:
            assert "--user" in cmd and cmd[cmd.index("--user") + 1] == expected_uid_gid
            return subprocess.CompletedProcess(cmd, 0, stdout="backup successfully verified\n", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    res_full = pg_lib.run_backup(
        base_dir=base_dir,
        pg_container="dalton-langalpha-postgres-1",
        mode="auto",
        tag="deploy",
        min_free_gb=1,
        now=dt.datetime(2026, 11, 30, 9, 30, 0, tzinfo=dt.timezone.utc),
        run_fn=create_autospec(subprocess.run, side_effect=_fake_run_full),
        disk_usage_fn=mock_usage,
    )
    assert res_full["system_identifier"] == "7440000000000000001"
    assert res_full["verified"] is True

    # Connecting to a DIFFERENT cluster (different system_identifier) for incremental MUST fail!
    def _fake_run_wrong_cluster(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "inspect", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="dalton-postgres:18-pgvector\n", stderr="")
        if cmd[:2] == ["docker", "exec"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="on|180006|104857600|9999999999999999999\n", stderr="")
        raise AssertionError(f"Should fail before calling {cmd}")

    with pytest.raises(pg_lib.BackupChainError, match="system_identifier"):
        pg_lib.run_backup(
            base_dir=base_dir,
            pg_container="dalton-langalpha-postgres-1",
            mode="auto",
            tag="scheduled",
            min_free_gb=1,
            now=dt.datetime(2026, 12, 1, 9, 30, 0, tzinfo=dt.timezone.utc),
            run_fn=create_autospec(subprocess.run, side_effect=_fake_run_wrong_cluster),
            disk_usage_fn=mock_usage,
        )


# ---------------------------------------------------------------------------
# 5. Shell Entrypoint Execution Tests (--help, strict project matching, end-to-end stubbed runs)
# ---------------------------------------------------------------------------


def _write_docker_stub(bin_dir: Path, base_dir: Path, restore_root: Path) -> Path:
    stub = bin_dir / "docker"
    stub.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
BASE_DIR="{base_dir}"
RESTORE_ROOT="{restore_root}"
cmd="${{1:-}}"
shift || true
case "$cmd" in
  ps)
    if [[ "$*" == *"com.docker.compose.project=missing-proj"* ]]; then
      exit 0
    fi
    if [[ "$*" == *"--format"* && "$*" == *"{{.Names}}"* ]]; then
      if [[ "$*" == *"-a"* ]]; then
        echo "dalton-langalpha-postgres-1"
      else
        echo "stub-pg-1"
      fi
      exit 0
    fi
    ;;
  inspect)
    if [[ "$*" == *"Config.Image"* ]]; then
      echo "dalton-postgres:18-pgvector"
      exit 0
    fi
    if [[ "$*" == *"State.Running"* ]]; then
      echo "true"
      exit 0
    fi
    if [[ "$*" == *"Mounts"* ]]; then
      echo "volume|langalpha-postgresql-data|/var/lib/docker/volumes/langalpha-postgresql-data/_data"
      exit 0
    fi
    ;;
  volume)
    sub="${{1:-}}"
    if [[ "$sub" == "inspect" ]]; then
      echo "/var/lib/docker/volumes/langalpha-postgresql-data/_data"
      exit 0
    fi
    ;;
  exec)
    sql="${{@: -1}}"
    if [[ "$sql" == *"pg_control_system"* ]]; then
      echo "on|180006|10485760|7440000000000000001"
      exit 0
    fi
    if [[ "$sql" == *"pg_is_in_recovery"* ]]; then
      echo "ready|1"
      exit 0
    fi
    if [[ "$sql" == *"FROM pg_class"* ]]; then
      echo "drill_items"
      exit 0
    fi
    if [[ "$sql" == *"SELECT count(*)"* ]]; then
      echo "4"
      exit 0
    fi
    ;;
  run)
    if [[ "$*" == *"test -f /probe/"* ]]; then
      exit 0
    fi
    if [[ "$*" == *"pg_basebackup"* ]]; then
      prev=""
      for tok in "$@"; do
        if [[ "$prev" == "-D" ]]; then
          rel="${{tok#/backups/}}"
          mkdir -p "${{BASE_DIR}}/${{rel}}"
          printf '18\\n' > "${{BASE_DIR}}/${{rel}}/PG_VERSION"
          printf '{{"PostgreSQL-Backup-Manifest-Version":2,"System-Identifier":7440000000000000001}}\\n' > "${{BASE_DIR}}/${{rel}}/backup_manifest"
        fi
        prev="$tok"
      done
      exit 0
    fi
    if [[ "$*" == *"pg_verifybackup"* ]]; then
      echo "backup successfully verified"
      exit 0
    fi
    if [[ "$*" == *"pg_combinebackup"* ]]; then
      prev=""
      for tok in "$@"; do
        if [[ "$prev" == "-o" ]]; then
          sub="${{tok#/restore_root/}}"
          mkdir -p "${{RESTORE_ROOT}}/${{sub}}"
          printf '18\\n' > "${{RESTORE_ROOT}}/${{sub}}/PG_VERSION"
          printf '{{"PostgreSQL-Backup-Manifest-Version":2,"System-Identifier":7440000000000000001}}\\n' > "${{RESTORE_ROOT}}/${{sub}}/backup_manifest"
        fi
        prev="$tok"
      done
      exit 0
    fi
    ;;
  create)
    echo "stub-cid-001"
    exit 0
    ;;
  start)
    echo "stub-cid-001"
    exit 0
    ;;
  rm)
    exit 0
    ;;
esac
echo "UNHANDLED STUB DOCKER: $cmd $*" >&2
exit 1
""",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return stub


def test_shell_entrypoints_help_and_stubbed_end_to_end(tmp_path: Path) -> None:
    # 1. --help succeeds on all 4 shell entrypoints
    for script in (STANDALONE_BACKUP_SH, STANDALONE_RESTORE_SH, PROD_BACKUP_SH, PROD_RESTORE_SH):
        res = subprocess.run(["bash", str(script), "--help"], capture_output=True, text=True, check=False)
        assert res.returncode == 0, f"{script} --help failed: {res.stderr}"
        assert "Usage:" in res.stdout

    # 2. Prod backup rejects removed --skip-mount-check; standalone restore rejects --output-dir
    r_skip = subprocess.run(["bash", str(PROD_BACKUP_SH), "--skip-mount-check"], capture_output=True, text=True, check=False)
    assert r_skip.returncode == 2
    r_out = subprocess.run(["bash", str(STANDALONE_RESTORE_SH), "--output-dir", "/tmp/x"], capture_output=True, text=True, check=False)
    assert r_out.returncode == 2

    # 3. End-to-end stubbed execution of standalone & prod backup + restore entrypoints
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    base_dir = tmp_path / "backups" / "pg-base"
    restore_root = tmp_path / "backups" / "pg-restore"
    _write_docker_stub(bin_dir, base_dir, restore_root)

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["DALTON_BACKUP_LOAD_ENV"] = "0"
    env["DALTON_REPO_PYTHON"] = sys.executable
    env["DALTON_EXTERNAL_MOUNT_ROOT"] = str(_find_mount_root(tmp_path))
    env["DALTON_BACKUP_ROOT"] = str(tmp_path / "backups")
    env["DALTON_PG_BASE_BACKUP_DIR"] = str(base_dir)
    env["DALTON_PG_BASE_RESTORE_DIR"] = str(restore_root)
    env["DALTON_PG_BASE_MIN_FREE_GB"] = "0"

    # Missing compose project MUST fail (never fall back to another project's postgres)
    r_miss = subprocess.run(
        ["bash", str(STANDALONE_BACKUP_SH), "--work-dir", str(tmp_path), "--project-name", "missing-proj"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_miss.returncode == 1
    assert "missing-proj" in r_miss.stderr

    # Standalone backup -> summary line exits 0 cleanly (no embedded Python SyntaxError!)
    r_sb = subprocess.run(
        ["bash", str(STANDALONE_BACKUP_SH), "--work-dir", str(tmp_path), "--pg-container", "stub-pg-1", "--full", "--tag", "init"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_sb.returncode == 0, f"standalone backup failed: {r_sb.stdout}\n{r_sb.stderr}"
    assert " ok  " in r_sb.stdout and "kind=full" in r_sb.stdout and "verified=true" in r_sb.stdout

    # Prod backup (with real verify-mount on tmp_path's mount root) -> incremental + summary line exits 0!
    r_pb = subprocess.run(
        ["bash", str(PROD_BACKUP_SH), "--pg-container", "stub-pg-1", "--incremental", "--tag", "deploy"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_pb.returncode == 0, f"prod backup failed: {r_pb.stdout}\n{r_pb.stderr}"
    assert " ok  " in r_pb.stdout and "kind=incremental" in r_pb.stdout and "tag=deploy" in r_pb.stdout

    # Standalone restore (default formatted text output + --cleanup) -> exits 0 and prints table counts!
    r_sr = subprocess.run(
        ["bash", str(STANDALONE_RESTORE_SH), "--work-dir", str(tmp_path), "--cleanup"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_sr.returncode == 0, f"standalone restore failed: {r_sr.stdout}\n{r_sr.stderr}"
    assert "Restore OK:" in r_sr.stdout
    assert "drill_items" in r_sr.stdout
    assert "combined_dir: removed" in r_sr.stdout

    # Prod restore -> exits 0 and prints table counts!
    r_pr = subprocess.run(
        ["bash", str(PROD_RESTORE_SH), "--cleanup"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_pr.returncode == 0, f"prod restore failed: {r_pr.stdout}\n{r_pr.stderr}"
    assert "Restore OK:" in r_pr.stdout
    assert "drill_items" in r_pr.stdout


# ---------------------------------------------------------------------------
# 6. Ops Status: Strict 36h Incremental Rule, Weekly Full Exemption, Shared Path, Corrupt Record Isolation
# ---------------------------------------------------------------------------


def _sample_sender_sig(code: str, detail: str) -> tuple[bool, int | None, str | None]:
    return True, 200, None


def test_ops_status_pg_basebackup_strict_36h_incr_rule_shared_path_and_bad_record_isolation(
    tmp_path: Path,
) -> None:
    utc = dt.timezone.utc
    now = dt.datetime(2026, 12, 5, 12, 0, 0, tzinfo=utc)  # Saturday of ISO week 2026-W49
    uid = os.getuid()

    custom_base_dir = tmp_path / "custom-pg-base"
    custom_base_dir.mkdir()

    # Exact-argument launchctl stub
    stub_launchctl = tmp_path / "launchctl"
    stub_launchctl.write_text(
        f"""#!/usr/bin/env bash
if [[ "$1" == "print" && "$2" == "gui/{uid}/com.dalton.pg-basebackup" ]]; then exit 0; fi
if [[ "$1" == "print" && "$2" == "gui/{uid}/com.dalton.pg-backup" ]]; then exit 0; fi
if [[ "$1" == "print" && "$2" == "gui/{uid}/com.dalton.backend-watchdog" ]]; then exit 0; fi
exit 1
""",
        encoding="utf-8",
    )
    stub_launchctl.chmod(0o755)

    # Plist points DALTON_PG_BASE_BACKUP_DIR to custom_base_dir -> exporter must share this path!
    plist_file = tmp_path / "com.dalton.pg-basebackup.plist"
    plist_file.write_bytes(
        plistlib.dumps(
            {
                "Label": "com.dalton.pg-basebackup",
                "StartCalendarInterval": {"Hour": 4, "Minute": 30},
                "EnvironmentVariables": {
                    "DALTON_PG_BASE_BACKUP_DIR": str(custom_base_dir),
                },
            }
        )
    )
    resolved_dir = ops_mod.resolve_pg_basebackup_dir(plist_file=plist_file, env={})
    assert resolved_dir == custom_base_dir

    # Case A: Healthy (full 3d ago, incremental 8h ago) -> status="on", 0 alerts
    full_ts = now - dt.timedelta(days=3)
    incr_ts = now - dt.timedelta(hours=8)
    r_full = _make_record(custom_base_dir, backup_id="full-1", kind="full", completed_at=full_ts, size_bytes=32 * 1024**3)
    r_incr = _make_record(
        custom_base_dir,
        backup_id="incr-1",
        kind="incremental",
        completed_at=incr_ts,
        chain_full_id="full-1",
        parent_id="full-1",
        size_bytes=800 * 1024**2,
    )
    pg_lib.atomic_write_json(
        custom_base_dir / pg_lib.STATUS_FILENAME,
        pg_lib.build_status_summary([r_full, r_incr], last_run_ok=True, updated_at=now),
    )

    job_ok = ops_mod.inspect_pg_basebackup_job(
        pg_basebackup_dir=None,  # resolved via plist!
        pg_basebackup_plist_file=plist_file,
        now=now,
        launchctl_bin=str(stub_launchctl),
        uid=uid,
    )
    assert job_ok["status"] == "on"
    assert job_ok["stale_reasons"] == []
    assert job_ok["corrupt_records"] == []

    # Case B: Weekly full day exemption (sole verified full in ISO week 12h ago, prev incr 37h ago) -> NO alert
    mon_evening = dt.datetime(2026, 11, 30, 16, 30, 0, tzinfo=utc)
    mon_full = {"backup_id": "full-mon", "kind": "full", "completed_at": (mon_evening - dt.timedelta(hours=12)).isoformat(), "verified": True}
    sun_incr = {"backup_id": "incr-sun", "kind": "incremental", "completed_at": (mon_evening - dt.timedelta(hours=37)).isoformat(), "verified": True}
    assert (
        ops_mod.evaluate_pg_basebackup_staleness(
            latest_full=mon_full,
            latest_incremental=sun_incr,
            verified_fulls_this_week=1,
            now=mon_evening,
            tz=utc,
        )
        == []
    )

    # Case C: Repeated full backups in same ISO week (verified_fulls_this_week == 2) MUST NOT suppress incremental alert!
    rep_issues = ops_mod.evaluate_pg_basebackup_staleness(
        latest_full=mon_full,
        latest_incremental=sun_incr,
        verified_fulls_this_week=2,
        now=mon_evening,
        tz=utc,
    )
    assert [i["reason"] for i in rep_issues] == ["incremental_overdue"]

    # Case D: >24h after weekly full with no new incremental -> exemption expired -> alerts!
    tue_morning = mon_evening + dt.timedelta(hours=13)  # 25h after mon_full, 50h after sun_incr
    expired_exempt = ops_mod.evaluate_pg_basebackup_staleness(
        latest_full=mon_full,
        latest_incremental=sun_incr,
        verified_fulls_this_week=1,
        now=tue_morning,
        tz=utc,
    )
    assert [i["reason"] for i in expired_exempt] == ["incremental_overdue"]

    # Case E: Corrupt meta record (non-numeric size_bytes) must NOT crash exporter; other jobs still export!
    (custom_base_dir / "meta" / "corrupt-bad.json").write_text(
        json.dumps(
            {
                "backup_id": "incr-bad",
                "kind": "incremental",
                "size_bytes": "not-a-number",
                "completed_at": now.isoformat(),
                "verified": True,
            }
        ),
        encoding="utf-8",
    )
    pg_log = tmp_path / "dalton-pg-backup.log"
    pg_log.write_text("2026-12-05 03:00:00 ok  14G /tmp/pg.dump\n", encoding="utf-8")
    pg_plist = tmp_path / "com.dalton.pg-backup.plist"
    pg_plist.write_bytes(plistlib.dumps({"Label": "com.dalton.pg-backup", "StartCalendarInterval": {"Hour": 3, "Minute": 0}}))
    wd_plist = tmp_path / "com.dalton.backend-watchdog.plist"
    wd_plist.write_bytes(plistlib.dumps({"Label": "com.dalton.backend-watchdog", "StartInterval": 60}))
    wd_failures = tmp_path / ".watchdog_failures"
    wd_failures.write_text("0\n", encoding="utf-8")
    out_path = tmp_path / "ops_jobs_status.json"

    sender = create_autospec(_sample_sender_sig, return_value=(True, 200, None))
    payload = ops_mod.export_once(
        output_path=out_path,
        pg_backup_log_file=pg_log,
        pg_backup_plist_file=pg_plist,
        backend_watchdog_plist_file=wd_plist,
        watchdog_failures_file=wd_failures,
        now=now,
        launchctl_bin=str(stub_launchctl),
        uid=uid,
        pg_basebackup_dir=custom_base_dir,
        pg_basebackup_plist_file=plist_file,
        pg_basebackup_alert_state_file=tmp_path / "alert_state.json",
        alert_sender=sender,
    )
    by_key = {j["key"]: j for j in payload["jobs"]}
    assert by_key["ops-db-backup"]["status"] == "on"
    assert by_key["ops-backend-watchdog"]["status"] == "on"
    assert by_key["ops-pg-basebackup"]["status"] == "partial"
    assert any("corrupt-bad.json" in c for c in by_key["ops-pg-basebackup"]["corrupt_records"])

    # Case F: Cooldown dedup when overdue
    stale_now = incr_ts + dt.timedelta(hours=37)
    job_stale = ops_mod.inspect_pg_basebackup_job(
        pg_basebackup_dir=custom_base_dir,
        pg_basebackup_plist_file=plist_file,
        now=stale_now,
        launchctl_bin=str(stub_launchctl),
        uid=uid,
    )
    assert "incremental_overdue" in job_stale["stale_reasons"]
    state_file = tmp_path / "dedup_state.json"
    d1 = ops_mod.dispatch_pg_basebackup_alerts(job_stale, state_file=state_file, now=stale_now, sender=sender)
    assert len(d1) == 1 and d1[0]["code"] == "backup_failed"
    d2 = ops_mod.dispatch_pg_basebackup_alerts(
        job_stale, state_file=state_file, now=stale_now + dt.timedelta(hours=2), sender=sender
    )
    assert d2 == []
    assert sender.call_count == 1


# ---------------------------------------------------------------------------
# 7. Launchd Plist Template Verification
# ---------------------------------------------------------------------------


def test_pg_basebackup_launchd_plist_template_valid_and_staggered(tmp_path: Path) -> None:
    raw = PLIST_TEMPLATE_PATH.read_text(encoding="utf-8")
    rendered = (
        raw.replace("__REPO__", str(tmp_path))
        .replace("__HOME__", str(tmp_path))
        .replace("__LOG_DIR__", str(tmp_path / "logs"))
    )
    parsed = plistlib.loads(rendered.encode("utf-8"))
    assert parsed["Label"] == "com.dalton.pg-basebackup"
    assert parsed["ProgramArguments"] == [
        "/bin/bash",
        f"{tmp_path}/scripts/dalton/ops/prod/pg_incremental_backup.sh",
    ]
    assert parsed["EnvironmentVariables"]["DALTON_PG_BASE_BACKUP_DIR"] == "/Volumes/EveSSD/Dalton/backups/pg-base"
    assert parsed["EnvironmentVariables"]["DALTON_PG_BASE_RESTORE_DIR"] == "/Volumes/EveSSD/Dalton/backups/pg-restore"

    sched = parsed["StartCalendarInterval"]
    old_parsed = plistlib.loads(
        OLD_PG_BACKUP_PLIST_PATH.read_text(encoding="utf-8")
        .replace("__REPO__", str(tmp_path))
        .replace("__HOME__", str(tmp_path))
        .replace("__LOG_DIR__", str(tmp_path / "logs"))
        .encode("utf-8")
    )
    old_sched = old_parsed["StartCalendarInterval"]
    assert (sched["Hour"], sched["Minute"]) != (old_sched["Hour"], old_sched["Minute"])
    assert (sched["Hour"], sched["Minute"]) == (4, 30)
