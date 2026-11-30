"""Unit tests for PostgreSQL 18 incremental physical backup, restore safety, retention, and ops alerting."""

from __future__ import annotations

from collections import namedtuple
import datetime as dt
import importlib.util
import json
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
    create_files: bool = True,
    create_manifest: bool = True,
) -> Any:
    bdir = base_dir / backup_id
    manifest = bdir / "backup_manifest"
    if create_files:
        bdir.mkdir(parents=True, exist_ok=True)
        if create_manifest:
            manifest.write_text('{"PostgreSQL-Backup-Manifest-Version": 2}\n', encoding="utf-8")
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
    )
    meta_dir = base_dir / pg_lib.META_DIRNAME
    meta_dir.mkdir(parents=True, exist_ok=True)
    pg_lib.atomic_write_json(meta_dir / f"{backup_id}.json", rec.to_dict())
    return rec


# ---------------------------------------------------------------------------
# 1. Full vs Incremental Decision Logic
# ---------------------------------------------------------------------------


def test_decide_backup_kind_auto_weekly_full_and_daily_incremental_chain(tmp_path: Path) -> None:
    utc = dt.timezone.utc
    # Monday 2026-11-30 (ISO week 2026-W49)
    mon = dt.datetime(2026, 11, 30, 9, 30, 0, tzinfo=utc)

    # Empty archive -> full
    d0 = pg_lib.decide_backup_kind([], base_dir=tmp_path, mode="auto", now=mon, tz=utc)
    assert d0.kind == "full"
    assert d0.reason == "no_verified_full_this_week"
    assert d0.parent is None

    # After Monday's verified full, Tuesday auto chooses incremental based on Monday's full
    r_full = _make_record(tmp_path, backup_id="full-20261130-093000Z", kind="full", completed_at=mon)
    tue = mon + dt.timedelta(days=1)
    d1 = pg_lib.decide_backup_kind([r_full], base_dir=tmp_path, mode="auto", now=tue, tz=utc)
    assert d1.kind == "incremental"
    assert d1.reason == "weekly_full_present"
    assert d1.parent is not None and d1.parent.backup_id == r_full.backup_id
    assert d1.chain_full_id == r_full.backup_id

    # After Tuesday's incremental, Wednesday auto chains onto Tuesday's incremental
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
    assert d2.chain_full_id == r_full.backup_id

    # Next Monday (ISO week 2026-W50) -> new weekly full
    next_mon = mon + dt.timedelta(days=7)
    d3 = pg_lib.decide_backup_kind([r_full, r_inc1], base_dir=tmp_path, mode="auto", now=next_mon, tz=utc)
    assert d3.kind == "full"
    assert d3.reason == "no_verified_full_this_week"


def test_decide_backup_kind_forced_modes_and_missing_manifest_fallback(tmp_path: Path) -> None:
    utc = dt.timezone.utc
    mon = dt.datetime(2026, 11, 30, 9, 30, 0, tzinfo=utc)

    # Forced --incremental with no parent fails loudly
    with pytest.raises(pg_lib.BackupChainError, match="backup_manifest"):
        pg_lib.decide_backup_kind([], base_dir=tmp_path, mode="incremental", now=mon, tz=utc)

    # Unverified full in current week does not satisfy auto incremental
    r_unver = _make_record(
        tmp_path,
        backup_id="full-20261130-090000Z",
        kind="full",
        completed_at=mon,
        verified=False,
    )
    d_unver = pg_lib.decide_backup_kind([r_unver], base_dir=tmp_path, mode="auto", now=mon + dt.timedelta(hours=2), tz=utc)
    assert d_unver.kind == "full"

    # Verified full missing backup_manifest on disk -> auto falls back to full
    r_broken = _make_record(
        tmp_path,
        backup_id="full-20261130-091500Z",
        kind="full",
        completed_at=mon,
        verified=True,
        create_manifest=False,
    )
    d_broken = pg_lib.decide_backup_kind([r_broken], base_dir=tmp_path, mode="auto", now=mon + dt.timedelta(hours=3), tz=utc)
    assert d_broken.kind == "full"

    # Forced --full overrides existing valid weekly full
    r_ok = _make_record(tmp_path, backup_id="full-20261130-093000Z", kind="full", completed_at=mon)
    d_forced = pg_lib.decide_backup_kind([r_ok], base_dir=tmp_path, mode="full", now=mon + dt.timedelta(hours=4), tz=utc)
    assert d_forced.kind == "full"
    assert d_forced.reason == "forced_full"

    # Forced --incremental works even across ISO week boundary using latest verified chain
    next_mon = mon + dt.timedelta(days=7)
    d_forced_inc = pg_lib.decide_backup_kind([r_ok], base_dir=tmp_path, mode="incremental", now=next_mon, tz=utc)
    assert d_forced_inc.kind == "incremental"
    assert d_forced_inc.reason == "forced_incremental"
    assert d_forced_inc.parent is not None and d_forced_inc.parent.backup_id == r_ok.backup_id


# ---------------------------------------------------------------------------
# 2. Retention & Pruning Selection
# ---------------------------------------------------------------------------


def test_select_and_prune_backups_4_week_full_and_owned_incrementals(tmp_path: Path) -> None:
    utc = dt.timezone.utc
    now = dt.datetime(2026, 12, 28, 10, 0, 0, tzinfo=utc)

    # 6 weekly full chains: ages 35d, 28d (expired), 21d, 14d, 7d, 0d (kept)
    full_ages = [35, 28, 21, 14, 7, 0]
    created_fulls: dict[int, Any] = {}
    created_incrs: dict[int, list[Any]] = {}
    for age in full_ages:
        ts = now - dt.timedelta(days=age)
        fid = f"full-age-{age:02d}d"
        created_fulls[age] = _make_record(tmp_path, backup_id=fid, kind="full", completed_at=ts)
        inc1 = _make_record(
            tmp_path,
            backup_id=f"incr-age-{age:02d}d-1",
            kind="incremental",
            completed_at=ts + dt.timedelta(days=1),
            chain_full_id=fid,
            parent_id=fid,
        )
        inc2 = _make_record(
            tmp_path,
            backup_id=f"incr-age-{age:02d}d-2",
            kind="incremental",
            completed_at=ts + dt.timedelta(days=2),
            chain_full_id=fid,
            parent_id=inc1.backup_id,
        )
        created_incrs[age] = [inc1, inc2]

    # Add an orphan incremental whose full backup is missing
    _make_record(
        tmp_path,
        backup_id="incr-orphan-01",
        kind="incremental",
        completed_at=now - dt.timedelta(days=2),
        chain_full_id="full-gone-forever",
        parent_id="full-gone-forever",
    )
    # Add an unrelated note file that prune must leave alone
    unrelated = tmp_path / "README.keep"
    unrelated.write_text("keep\n", encoding="utf-8")

    records = pg_lib.load_backup_records(tmp_path)
    plan = pg_lib.select_backups_to_prune(records, retain_full_weeks=4, now=now)

    assert set(plan.kept_full_ids) == {"full-age-21d", "full-age-14d", "full-age-07d", "full-age-00d"}
    assert set(plan.pruned_full_ids) == {"full-age-35d", "full-age-28d"}

    # Every incremental of expired fulls + orphan must be pruned BEFORE expired fulls
    expected_pruned = {
        "full-age-35d",
        "incr-age-35d-1",
        "incr-age-35d-2",
        "full-age-28d",
        "incr-age-28d-1",
        "incr-age-28d-2",
        "incr-orphan-01",
    }
    assert set(plan.prune_ids) == expected_pruned
    # Verify incrementals appear before their owning full backup in prune order
    assert plan.prune_ids.index("incr-age-35d-1") < plan.prune_ids.index("full-age-35d")
    assert plan.prune_ids.index("incr-age-28d-2") < plan.prune_ids.index("full-age-28d")

    stats = pg_lib.prune_expired_backups(tmp_path, retain_full_weeks=4, now=now)
    assert stats["pruned_count"] == len(expected_pruned)
    assert stats["kept_count"] == 4 * 3  # 4 kept fulls + 8 owned incrementals
    for bid in expected_pruned:
        assert not (tmp_path / bid).exists()
        assert not (tmp_path / pg_lib.META_DIRNAME / f"{bid}.json").exists()
    for age in (21, 14, 7, 0):
        assert (tmp_path / f"full-age-{age:02d}d").is_dir()
        assert (tmp_path / f"incr-age-{age:02d}d-1").is_dir()
        assert (tmp_path / f"incr-age-{age:02d}d-2").is_dir()
    assert unrelated.is_file()


def test_select_backups_to_prune_never_deletes_newest_verified_full(tmp_path: Path) -> None:
    utc = dt.timezone.utc
    now = dt.datetime(2026, 12, 28, 10, 0, 0, tzinfo=utc)
    old_full = _make_record(
        tmp_path,
        backup_id="full-very-old",
        kind="full",
        completed_at=now - dt.timedelta(days=90),
    )
    old_inc = _make_record(
        tmp_path,
        backup_id="incr-very-old",
        kind="incremental",
        completed_at=now - dt.timedelta(days=89),
        chain_full_id=old_full.backup_id,
        parent_id=old_full.backup_id,
    )
    plan = pg_lib.select_backups_to_prune([old_full, old_inc], retain_full_weeks=4, now=now)
    assert plan.prune_ids == ()
    assert plan.kept_full_ids == ("full-very-old",)
    assert set(plan.keep_ids) == {"full-very-old", "incr-very-old"}


# ---------------------------------------------------------------------------
# 3. Restore Chain Resolution & Production Volume/Container Protection
# ---------------------------------------------------------------------------


def test_resolve_restore_chain_latest_and_specific_target(tmp_path: Path) -> None:
    utc = dt.timezone.utc
    t0 = dt.datetime(2026, 11, 30, 9, 30, 0, tzinfo=utc)
    r_full = _make_record(tmp_path, backup_id="full-1", kind="full", completed_at=t0)
    r_inc1 = _make_record(
        tmp_path,
        backup_id="incr-1",
        kind="incremental",
        completed_at=t0 + dt.timedelta(days=1),
        chain_full_id="full-1",
        parent_id="full-1",
    )
    r_inc2 = _make_record(
        tmp_path,
        backup_id="incr-2",
        kind="incremental",
        completed_at=t0 + dt.timedelta(days=2),
        chain_full_id="full-1",
        parent_id="incr-1",
    )
    records = [r_full, r_inc1, r_inc2]

    latest_chain = pg_lib.resolve_restore_chain(records, base_dir=tmp_path)
    assert [r.backup_id for r in latest_chain] == ["full-1", "incr-1", "incr-2"]

    mid_chain = pg_lib.resolve_restore_chain(records, base_dir=tmp_path, target_id="incr-1")
    assert [r.backup_id for r in mid_chain] == ["full-1", "incr-1"]

    full_only = pg_lib.resolve_restore_chain(records, base_dir=tmp_path, target_id="full-1")
    assert [r.backup_id for r in full_only] == ["full-1"]


def test_validate_restore_targets_refuses_production_volumes_containers_and_nonempty_dirs(
    tmp_path: Path,
) -> None:
    base_dir = tmp_path / "pg-base"
    base_dir.mkdir()
    fresh_out = tmp_path / "restore-out"

    # Production container names rejected
    for bad_container in ("dalton-langalpha-postgres-1", "postgres", "langalpha-postgres-1"):
        with pytest.raises(pg_lib.RestoreSafetyError, match="protected/production container"):
            pg_lib.validate_restore_targets(
                output_dir=fresh_out,
                container_name=bad_container,
                base_dir=base_dir,
            )

    # Dynamic source container / existing container rejected
    with pytest.raises(pg_lib.RestoreSafetyError, match="protected/production container"):
        pg_lib.validate_restore_targets(
            output_dir=fresh_out,
            container_name="custom-prod-pg",
            forbidden_containers=["custom-prod-pg"],
        )
    with pytest.raises(pg_lib.RestoreSafetyError, match="existing container"):
        pg_lib.validate_restore_targets(
            output_dir=fresh_out,
            container_name="already-running-tmp",
            existing_containers=["already-running-tmp"],
        )

    # Production Docker volume names rejected
    for bad_vol in (
        "langalpha-postgresql-data",
        "dalton-langalpha_langalpha-postgresql-data",
        "client-prod_postgresql-data",
        "client-postgresql-data",
    ):
        with pytest.raises(pg_lib.RestoreSafetyError, match="protected/production Docker volume"):
            pg_lib.validate_restore_targets(
                output_dir=fresh_out,
                container_name="dalton-pg-restore-safe-1",
                volume_name=bad_vol,
                base_dir=base_dir,
            )

    # Existing Docker volume rejected
    with pytest.raises(pg_lib.RestoreSafetyError, match="existing Docker volume"):
        pg_lib.validate_restore_targets(
            output_dir=fresh_out,
            container_name="dalton-pg-restore-safe-1",
            volume_name="existing-vol-1",
            existing_volumes=["existing-vol-1"],
        )

    # Non-empty output dir & dir inside base_dir rejected
    nonempty = tmp_path / "nonempty"
    nonempty.mkdir()
    (nonempty / "file.txt").write_text("data", encoding="utf-8")
    with pytest.raises(pg_lib.RestoreSafetyError, match="new or empty"):
        pg_lib.validate_restore_targets(
            output_dir=nonempty,
            container_name="dalton-pg-restore-safe-1",
            base_dir=base_dir,
        )
    with pytest.raises(pg_lib.RestoreSafetyError, match="inside backup archive"):
        pg_lib.validate_restore_targets(
            output_dir=base_dir / "nested-out",
            container_name="dalton-pg-restore-safe-1",
            base_dir=base_dir,
        )

    # Clean brand-new targets succeed
    pg_lib.validate_restore_targets(
        output_dir=fresh_out,
        container_name="dalton-pg-restore-safe-1",
        volume_name="dalton-pg-restore-vol-safe-1",
        base_dir=base_dir,
    )


# ---------------------------------------------------------------------------
# 4. Pre-backup Free Space Check & Mocked run_backup (create_autospec)
# ---------------------------------------------------------------------------


def test_check_free_space_rejects_insufficient_and_accepts_sufficient(tmp_path: Path) -> None:
    mock_usage = create_autospec(
        shutil.disk_usage,
        return_value=_DiskUsage(total=100 * 1024**3, used=90 * 1024**3, free=10 * 1024**3),
    )
    req = pg_lib.compute_required_free_bytes(kind="full", cluster_size_bytes=32 * 1024**3, min_free_gb=50)
    assert req == 50 * 1024**3

    with pytest.raises(pg_lib.InsufficientSpaceError, match="Insufficient free space"):
        pg_lib.check_free_space(tmp_path, required_bytes=req, disk_usage_fn=mock_usage)
    mock_usage.assert_called_once()

    mock_usage_ok = create_autospec(
        shutil.disk_usage,
        return_value=_DiskUsage(total=1000 * 1024**3, used=100 * 1024**3, free=900 * 1024**3),
    )
    free_b, req_b = pg_lib.check_free_space(tmp_path, required_bytes=req, disk_usage_fn=mock_usage_ok)
    assert free_b == 900 * 1024**3
    assert req_b == req


def test_run_backup_full_and_verify_failure_and_password_not_in_argv(tmp_path: Path) -> None:
    base_dir = tmp_path / "pg-base"
    captured_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(list(cmd))
        # Ensure PGPASSWORD value never leaks into process argv
        for tok in cmd:
            assert "super-secret-pw" not in str(tok)
        if cmd[:3] == ["docker", "inspect", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="dalton-postgres:18-pgvector\n", stderr="")
        if cmd[:2] == ["docker", "exec"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="on|180006|104857600\n", stderr="")
        if "test -f /probe/" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_basebackup" in cmd:
            # Simulate pg_basebackup creating plain files in staging dir
            d_idx = cmd.index("-D")
            rel = cmd[d_idx + 1].removeprefix("/backups/")
            stage_path = base_dir / rel
            stage_path.mkdir(parents=True, exist_ok=True)
            (stage_path / "PG_VERSION").write_text("18\n", encoding="utf-8")
            (stage_path / "backup_manifest").write_text('{"PostgreSQL-Backup-Manifest-Version": 2}\n', encoding="utf-8")
            assert "-Fp" in cmd and "-X" in cmd and "stream" in cmd
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_verifybackup" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="backup successfully verified\n", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    mock_run = create_autospec(subprocess.run, side_effect=_fake_run)
    mock_usage = create_autospec(
        shutil.disk_usage,
        return_value=_DiskUsage(total=500 * 1024**3, used=10 * 1024**3, free=490 * 1024**3),
    )

    res = pg_lib.run_backup(
        base_dir=base_dir,
        pg_container="dalton-langalpha-postgres-1",
        mode="auto",
        tag="deploy",
        min_free_gb=1,
        pg_password="super-secret-pw",
        now=dt.datetime(2026, 11, 30, 9, 30, 0, tzinfo=dt.timezone.utc),
        run_fn=mock_run,
        disk_usage_fn=mock_usage,
    )
    assert res["kind"] == "full"
    assert res["tag"] == "deploy"
    assert res["verified"] is True
    assert (base_dir / res["backup_id"] / "backup_manifest").is_file()
    assert (base_dir / pg_lib.META_DIRNAME / f"{res['backup_id']}.json").is_file()
    status_doc = json.loads((base_dir / pg_lib.STATUS_FILENAME).read_text(encoding="utf-8"))
    assert status_doc["last_run_ok"] is True
    assert status_doc["latest_full"]["backup_id"] == res["backup_id"]

    # Now simulate pg_verifybackup failure on an incremental backup -> must NOT publish
    def _fake_run_verify_fail(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "inspect", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="dalton-postgres:18-pgvector\n", stderr="")
        if cmd[:2] == ["docker", "exec"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="on|180006|104857600\n", stderr="")
        if "test -f /probe/" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_basebackup" in cmd:
            d_idx = cmd.index("-D")
            rel = cmd[d_idx + 1].removeprefix("/backups/")
            stage_path = base_dir / rel
            stage_path.mkdir(parents=True, exist_ok=True)
            (stage_path / "backup_manifest").write_text("corrupt", encoding="utf-8")
            assert any(tok.startswith("--incremental=/backups/full-") for tok in cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_verifybackup" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="checksum mismatch")
        raise AssertionError(f"Unexpected command: {cmd}")

    mock_run_fail = create_autospec(subprocess.run, side_effect=_fake_run_verify_fail)
    with pytest.raises(pg_lib.BackupError, match="pg_verifybackup failed"):
        pg_lib.run_backup(
            base_dir=base_dir,
            pg_container="dalton-langalpha-postgres-1",
            mode="auto",
            tag="scheduled",
            min_free_gb=1,
            now=dt.datetime(2026, 12, 1, 9, 30, 0, tzinfo=dt.timezone.utc),
            run_fn=mock_run_fail,
            disk_usage_fn=mock_usage,
        )
    # Staging directory must be cleaned up and only the earlier full backup remains in meta/
    assert list((base_dir / pg_lib.STAGING_DIRNAME).iterdir()) == []
    assert len(pg_lib.load_backup_records(base_dir)) == 1
    status_after = json.loads((base_dir / pg_lib.STATUS_FILENAME).read_text(encoding="utf-8"))
    assert status_after["last_run_ok"] is False
    assert "pg_verifybackup failed" in (status_after["last_error"] or "")


# ---------------------------------------------------------------------------
# 5. Ops Status Inspection, Alert Thresholds (36h / 8d) & Cooldown Dedup
# ---------------------------------------------------------------------------


def _sample_sender_sig(code: str, detail: str) -> tuple[bool, int | None, str | None]:
    return True, 200, None


def test_ops_status_pg_basebackup_thresholds_and_alerts(tmp_path: Path) -> None:
    utc = dt.timezone.utc
    now = dt.datetime(2026, 12, 5, 12, 0, 0, tzinfo=utc)

    base_dir = tmp_path / "pg-base"
    base_dir.mkdir()

    # Fake launchctl reporting com.dalton.pg-basebackup as loaded
    stub_launchctl = tmp_path / "launchctl"
    stub_launchctl.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$*" == *"com.dalton.pg-basebackup"* ]]; then exit 0; fi\n'
        "exit 1\n",
        encoding="utf-8",
    )
    stub_launchctl.chmod(0o755)

    plist_file = tmp_path / "com.dalton.pg-basebackup.plist"
    plist_file.write_bytes(
        plistlib.dumps(
            {
                "Label": "com.dalton.pg-basebackup",
                "StartCalendarInterval": {"Hour": 4, "Minute": 30},
            }
        )
    )

    # Case A: Healthy (full 3 days ago, incremental 8 hours ago) -> status="on", no alerts
    full_ts = now - dt.timedelta(days=3)
    incr_ts = now - dt.timedelta(hours=8)
    r_full = _make_record(base_dir, backup_id="full-1", kind="full", completed_at=full_ts, size_bytes=32 * 1024**3)
    r_incr = _make_record(
        base_dir,
        backup_id="incr-1",
        kind="incremental",
        completed_at=incr_ts,
        chain_full_id="full-1",
        parent_id="full-1",
        size_bytes=800 * 1024**2,
    )
    pg_lib.atomic_write_json(
        base_dir / pg_lib.STATUS_FILENAME,
        pg_lib.build_status_summary([r_full, r_incr], last_run_ok=True, updated_at=now),
    )

    job_ok = ops_mod.inspect_pg_basebackup_job(
        pg_basebackup_dir=base_dir,
        pg_basebackup_plist_file=plist_file,
        now=now,
        launchctl_bin=str(stub_launchctl),
    )
    assert job_ok["key"] == "ops-pg-basebackup"
    assert job_ok["status"] == "on"
    assert job_ok["stale_reasons"] == []
    assert job_ok["latest_full"]["verified"] is True
    assert job_ok["latest_incremental"]["verified"] is True
    assert "校验通过" in (job_ok["last_result"] or "")
    assert job_ok["next_run_at"] is not None

    sender_ok = create_autospec(_sample_sender_sig, return_value=(True, 200, None))
    state_file = tmp_path / "alert_state.json"
    dispatched_ok = ops_mod.dispatch_pg_basebackup_alerts(
        job_ok, state_file=state_file, now=now, sender=sender_ok
    )
    assert dispatched_ok == []
    sender_ok.assert_not_called()

    # Case B: Full-backup day (full 12h ago, previous incremental 37h ago) -> NO false alarm!
    full_day_issues = ops_mod.evaluate_pg_basebackup_staleness(
        latest_full={"backup_id": "full-today", "kind": "full", "completed_at": (now - dt.timedelta(hours=12)).isoformat(), "verified": True},
        latest_incremental={"backup_id": "incr-prev", "kind": "incremental", "completed_at": (now - dt.timedelta(hours=37)).isoformat(), "verified": True},
        now=now,
    )
    assert full_day_issues == []

    # Case C: Incremental overdue (>36h since latest verified backup) -> status="partial", alerts!
    stale_incr_now = incr_ts + dt.timedelta(hours=37)
    job_stale_incr = ops_mod.inspect_pg_basebackup_job(
        pg_basebackup_dir=base_dir,
        pg_basebackup_plist_file=plist_file,
        now=stale_incr_now,
        launchctl_bin=str(stub_launchctl),
    )
    assert job_stale_incr["status"] == "partial"
    assert job_stale_incr["stale_reasons"] == ["incremental_overdue"]

    sender_alert = create_autospec(_sample_sender_sig, return_value=(True, 200, None))
    dispatched_1 = ops_mod.dispatch_pg_basebackup_alerts(
        job_stale_incr, state_file=state_file, now=stale_incr_now, sender=sender_alert
    )
    assert len(dispatched_1) == 1
    assert dispatched_1[0]["code"] == "backup_failed"
    assert dispatched_1[0]["reasons"] == ["incremental_overdue"]
    sender_alert.assert_called_once()

    # Within 6h cooldown -> deduplicated (no second send)
    dispatched_dup = ops_mod.dispatch_pg_basebackup_alerts(
        job_stale_incr,
        state_file=state_file,
        now=stale_incr_now + dt.timedelta(hours=2),
        sender=sender_alert,
    )
    assert dispatched_dup == []
    assert sender_alert.call_count == 1

    # Case D: Full overdue (>8 days since latest verified full, even with fresh incremental 2h ago)
    full_overdue_issues = ops_mod.evaluate_pg_basebackup_staleness(
        latest_full={"backup_id": "full-old", "kind": "full", "completed_at": (now - dt.timedelta(days=8, hours=1)).isoformat(), "verified": True},
        latest_incremental={"backup_id": "incr-fresh", "kind": "incremental", "completed_at": (now - dt.timedelta(hours=2)).isoformat(), "verified": True},
        now=now,
    )
    assert [i["reason"] for i in full_overdue_issues] == ["full_overdue"]

    # Case E: Unverified backup does not satisfy freshness
    unver_issues = ops_mod.evaluate_pg_basebackup_staleness(
        latest_full={"backup_id": "full-unver", "kind": "full", "completed_at": (now - dt.timedelta(hours=1)).isoformat(), "verified": False},
        latest_incremental=None,
        now=now,
    )
    assert {i["reason"] for i in unver_issues} == {"full_overdue", "incremental_overdue"}

    # Case F: Uninitialized (not enabled, no backups) -> no alerts
    uninit_job = {
        "key": "ops-pg-basebackup",
        "status": "off",
        "latest_full": None,
        "latest_incremental": None,
        "latest_verified": None,
        "last_run_at": None,
    }
    uninit_alerts, _ = ops_mod.evaluate_pg_basebackup_alerts(uninit_job, now=now)
    assert uninit_alerts == []


# ---------------------------------------------------------------------------
# 6. Launchd Plist Template Verification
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
