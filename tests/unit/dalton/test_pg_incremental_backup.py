"""Unit tests for PostgreSQL 18 incremental physical backup, restore safety, retention, entrypoints, and ops alerting."""

from __future__ import annotations

from collections import namedtuple
import datetime as dt
import errno
import fcntl
import importlib.util
import json
import math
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


@pytest.fixture(autouse=True)
def _isolate_pg_basebackup_detail_log(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Redirect DALTON_PG_BASEBACKUP_DETAIL_LOG into tmp_path for every test in this module."""
    monkeypatch.setenv(
        "DALTON_PG_BASEBACKUP_DETAIL_LOG",
        str(tmp_path / "pg-basebackup-detail.log"),
    )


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
    manifest_sha256 = ""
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
            manifest_sha256 = pg_lib.compute_file_sha256(manifest)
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
        manifest_sha256=manifest_sha256,
    )
    meta_dir = base_dir / pg_lib.META_DIRNAME
    meta_dir.mkdir(parents=True, exist_ok=True)
    pg_lib.atomic_write_json(meta_dir / f"{backup_id}.json", rec.to_dict())
    lock_file = base_dir / pg_lib.LOCK_FILENAME
    if not lock_file.exists():
        lock_file.write_text("", encoding="utf-8")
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

    # Restore chain resolution must also reject the broken chain and prompt --full
    with pytest.raises(pg_lib.BackupChainError, match="下一次改做全量"):
        pg_lib.resolve_restore_chain(records, base_dir=tmp_path, target_id="incr-2")


def test_chain_strict_verified_bool_and_manifest_sha256_integrity(tmp_path: Path) -> None:
    utc = dt.timezone.utc
    mon = dt.datetime(2026, 11, 30, 9, 30, 0, tzinfo=utc)

    # 1. String "false" MUST be rejected as non-boolean (never coerced via bool("false") == True)
    bad_payload = {
        "backup_id": "full-str-bool",
        "kind": "full",
        "chain_full_id": "full-str-bool",
        "created_at": mon.isoformat(),
        "completed_at": mon.isoformat(),
        "verified": "false",
    }
    with pytest.raises(ValueError, match="boolean"):
        pg_lib.BackupRecord.from_dict(bad_payload)

    # 2. Replacing backup_manifest with different content (same cluster, different SHA-256) MUST fail
    r_full = _make_record(tmp_path, backup_id="full-sha", kind="full", completed_at=mon)
    r_inc1 = _make_record(
        tmp_path,
        backup_id="incr-sha",
        kind="incremental",
        completed_at=mon + dt.timedelta(days=1),
        chain_full_id="full-sha",
        parent_id="full-sha",
    )
    # Tamper parent manifest after publish
    (tmp_path / "full-sha" / "backup_manifest").write_text(
        json.dumps({"PostgreSQL-Backup-Manifest-Version": 2, "System-Identifier": 7440000000000000001, "tampered": True})
        + "\n",
        encoding="utf-8",
    )
    records = [r_full, r_inc1]

    # Auto mode falls back to full when manifest digest mismatches
    d_auto = pg_lib.decide_backup_kind(records, base_dir=tmp_path, mode="auto", now=mon + dt.timedelta(days=2), tz=utc)
    assert d_auto.kind == "full"
    assert d_auto.reason == "chain_broken_fallback_full"

    # Forced incremental & restore fail loudly with SHA-256 mismatch and --full guidance
    with pytest.raises(pg_lib.BackupChainError, match="SHA-256"):
        pg_lib.decide_backup_kind(
            records, base_dir=tmp_path, mode="incremental", now=mon + dt.timedelta(days=2), tz=utc
        )
    with pytest.raises(pg_lib.BackupChainError, match="下一次改做全量"):
        pg_lib.resolve_restore_chain(records, base_dir=tmp_path, target_id="incr-sha")


# ---------------------------------------------------------------------------
# 2. Child-First Retention Pruning
# ---------------------------------------------------------------------------


def test_select_and_prune_backups_child_first_and_2_full_retention(tmp_path: Path) -> None:
    utc = dt.timezone.utc
    now = dt.datetime(2026, 12, 28, 10, 0, 0, tzinfo=utc)

    for age in (21, 14, 7, 0):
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
    # Default retention keeps the newest 2 verified full backups and all of their incrementals.
    plan = pg_lib.select_backups_to_prune(records, now=now)

    assert set(plan.kept_full_ids) == {"full-age-07d", "full-age-00d"}
    assert set(plan.pruned_full_ids) == {"full-age-21d", "full-age-14d"}
    # Child-first invariant: deeper child incr-*-2 MUST be deleted before incr-*-1, and both before full-*!
    assert plan.prune_ids.index("incr-age-21d-2") < plan.prune_ids.index("incr-age-21d-1")
    assert plan.prune_ids.index("incr-age-21d-1") < plan.prune_ids.index("full-age-21d")
    assert plan.prune_ids.index("incr-age-14d-2") < plan.prune_ids.index("incr-age-14d-1")
    assert plan.prune_ids.index("incr-age-14d-1") < plan.prune_ids.index("full-age-14d")

    stats = pg_lib.prune_expired_backups(tmp_path, now=now)
    assert stats["pruned_count"] == 6
    assert stats["kept_count"] == 6
    assert stats["warnings"] == []


def test_prune_preserves_entire_chain_when_metadata_missing_or_corrupt(tmp_path: Path) -> None:
    utc = dt.timezone.utc
    now = dt.datetime(2026, 12, 28, 10, 0, 0, tzinfo=utc)

    # Case A: Leaf incremental directory exists on disk with MISSING metadata JSON.
    # Because its owning chain cannot be determined, pruning MUST pause and preserve its parent & full!
    dir_a = tmp_path / "case_missing_leaf_meta"
    for age, label in ((21, "old"), (7, "mid"), (0, "new")):
        ts = now - dt.timedelta(days=age)
        fid = f"full-{label}"
        _make_record(dir_a, backup_id=fid, kind="full", completed_at=ts)
        i1 = _make_record(
            dir_a,
            backup_id=f"incr-{label}-1",
            kind="incremental",
            completed_at=ts + dt.timedelta(days=1),
            chain_full_id=fid,
            parent_id=fid,
        )
        _make_record(
            dir_a,
            backup_id=f"incr-{label}-2",
            kind="incremental",
            completed_at=ts + dt.timedelta(days=2),
            chain_full_id=fid,
            parent_id=i1.backup_id,
        )
    # Delete leaf metadata of the expired chain -> cannot attribute incr-old-2 -> pause pruning!
    (dir_a / pg_lib.META_DIRNAME / "incr-old-2.json").unlink()

    stats_a = pg_lib.prune_expired_backups(dir_a, retain_full_count=2, now=now)
    assert stats_a["pruned_ids"] == []
    assert (dir_a / "full-old").is_dir()
    assert (dir_a / "incr-old-1").is_dir()
    assert (dir_a / "incr-old-2").is_dir()
    assert any("missing_meta_for_backup_dir:incr-old-2" in w for w in stats_a["warnings"])
    assert any("prune_paused_unattributed_meta" in w for w in stats_a["warnings"])

    # Case B: Leaf incremental metadata is corrupt (non-bool verified) BUT partial JSON identifies parent_id/chain_full_id.
    # The owning chain (parent incremental + root full) MUST be protected with warning, while an unrelated
    # clean expired chain (full-ancient) is still pruned cleanly!
    dir_b = tmp_path / "case_corrupt_attributed_leaf"
    for age, label in ((28, "ancient"), (21, "corrupt-chain"), (7, "mid"), (0, "new")):
        ts = now - dt.timedelta(days=age)
        fid = f"full-{label}"
        _make_record(dir_b, backup_id=fid, kind="full", completed_at=ts)
        i1 = _make_record(
            dir_b,
            backup_id=f"incr-{label}-1",
            kind="incremental",
            completed_at=ts + dt.timedelta(days=1),
            chain_full_id=fid,
            parent_id=fid,
        )
        if label == "corrupt-chain":
            i2 = _make_record(
                dir_b,
                backup_id="incr-corrupt-chain-2",
                kind="incremental",
                completed_at=ts + dt.timedelta(days=2),
                chain_full_id=fid,
                parent_id=i1.backup_id,
            )
            bad_meta = i2.to_dict()
            bad_meta["verified"] = "yes"  # invalid non-bool triggers BackupRecord.from_dict failure
            (dir_b / pg_lib.META_DIRNAME / "incr-corrupt-chain-2.json").write_text(
                json.dumps(bad_meta), encoding="utf-8"
            )
    # Also add a corrupt full metadata whose incremental references it
    _make_record(dir_b, backup_id="full-bad-root", kind="full", completed_at=now - dt.timedelta(days=35))
    _make_record(
        dir_b,
        backup_id="incr-under-bad-root",
        kind="incremental",
        completed_at=now - dt.timedelta(days=34),
        chain_full_id="full-bad-root",
        parent_id="full-bad-root",
    )
    (dir_b / pg_lib.META_DIRNAME / "full-bad-root.json").write_text("{corrupt json", encoding="utf-8")

    stats_b = pg_lib.prune_expired_backups(dir_b, retain_full_count=2, now=now)
    # ONLY full-ancient + incr-ancient-1 are removed; corrupt-chain & bad-root chains are preserved!
    assert stats_b["pruned_ids"] == ["incr-ancient-1", "full-ancient"]
    assert (dir_b / "full-corrupt-chain").is_dir()
    assert (dir_b / "incr-corrupt-chain-1").is_dir()
    assert (dir_b / "incr-corrupt-chain-2").is_dir()
    assert (dir_b / "full-bad-root").is_dir()
    assert (dir_b / "incr-under-bad-root").is_dir()
    assert any("incr-corrupt-chain-2.json" in w for w in stats_b["warnings"])
    assert any("full-bad-root.json" in w for w in stats_b["warnings"])


def test_prune_damaged_full_not_counted_toward_retention_quota(tmp_path: Path) -> None:
    """Codex R5 high #1: when full-2 only has meta JSON (dir deleted or manifest tampered),
    publishing full-3 MUST NOT cause full-1 (valid) to be pruned, because damaged full-2 does not
    occupy one of the 2 retained full slots and emits a warning.
    """
    utc = dt.timezone.utc
    now = dt.datetime(2026, 12, 28, 10, 0, 0, tzinfo=utc)

    # 1. full-1 (valid) + incr-1, full-2 (meta only: dir deleted!), full-3 (valid)
    dir_a = tmp_path / "missing_dir"
    _make_record(dir_a, backup_id="full-1", kind="full", completed_at=now - dt.timedelta(days=14))
    _make_record(
        dir_a,
        backup_id="incr-1",
        kind="incremental",
        completed_at=now - dt.timedelta(days=13),
        chain_full_id="full-1",
        parent_id="full-1",
    )
    _make_record(dir_a, backup_id="full-2", kind="full", completed_at=now - dt.timedelta(days=7))
    shutil.rmtree(dir_a / "full-2")  # only meta/full-2.json remains!
    _make_record(dir_a, backup_id="full-3", kind="full", completed_at=now)

    stats_a = pg_lib.prune_expired_backups(dir_a, retain_full_count=2, now=now)
    assert stats_a["pruned_ids"] == []
    assert (dir_a / "full-1").is_dir()
    assert (dir_a / "incr-1").is_dir()
    assert (dir_a / "full-3").is_dir()
    assert any("prune_damaged_full_not_counted:full-2" in w for w in stats_a["warnings"])

    # Once a 3rd CURRENTLY VALID full (full-4) is published, full-1 can be pruned while keeping full-3 & full-4 (2 valid)
    # and leaving damaged full-2 intact with warning for operator inspection.
    _make_record(dir_a, backup_id="full-4", kind="full", completed_at=now + dt.timedelta(days=7))
    stats_a2 = pg_lib.prune_expired_backups(dir_a, retain_full_count=2, now=now + dt.timedelta(days=7))
    assert stats_a2["pruned_ids"] == ["incr-1", "full-1"]
    assert (dir_a / "full-3").is_dir()
    assert (dir_a / "full-4").is_dir()
    assert (dir_a / pg_lib.META_DIRNAME / "full-2.json").is_file()
    assert any("prune_damaged_full_not_counted:full-2" in w for w in stats_a2["warnings"])

    # 2. Tampered backup_manifest SHA-256 on full-2 -> also does not occupy a valid slot!
    dir_b = tmp_path / "tampered_manifest"
    _make_record(dir_b, backup_id="full-1", kind="full", completed_at=now - dt.timedelta(days=14))
    _make_record(dir_b, backup_id="full-2", kind="full", completed_at=now - dt.timedelta(days=7))
    (dir_b / "full-2" / "backup_manifest").write_text('{"tampered": true}\n', encoding="utf-8")
    _make_record(dir_b, backup_id="full-3", kind="full", completed_at=now)

    stats_b = pg_lib.prune_expired_backups(dir_b, retain_full_count=2, now=now)
    assert stats_b["pruned_ids"] == []
    assert (dir_b / "full-1").is_dir()
    assert any("prune_damaged_full_not_counted:full-2" in w for w in stats_b["warnings"])


def test_run_backup_succeeds_and_warns_with_path_when_old_manifest_raises_eio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex R7 high: injecting OSError(EIO) on an old full backup's backup_manifest stat()/read
    MUST NOT abort a new backup; the unreadable full does not consume a retention slot, neither it
    nor an older valid chain (full-1 + incr-1) is deleted, and warnings include the manifest path.
    """
    utc = dt.timezone.utc
    now = dt.datetime(2026, 11, 28, 9, 30, 0, tzinfo=utc)
    base_dir = tmp_path / "pg-base"
    _make_record(base_dir, backup_id="full-1", kind="full", completed_at=now - dt.timedelta(days=14))
    _make_record(
        base_dir,
        backup_id="incr-1",
        kind="incremental",
        completed_at=now - dt.timedelta(days=13),
        chain_full_id="full-1",
        parent_id="full-1",
    )
    _make_record(base_dir, backup_id="full-2", kind="full", completed_at=now - dt.timedelta(days=7))
    bad_manifest = (base_dir / "full-2" / "backup_manifest").resolve()

    orig_path_stat = Path.stat

    def _eio_stat(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.resolve(strict=False) == bad_manifest:
            raise OSError(errno.EIO, "Input/output error", str(self))
        return orig_path_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _eio_stat)

    def _fake_docker_ok(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "inspect", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="dalton-postgres:18-pgvector\n", stderr="")
        if cmd[:2] == ["docker", "exec"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="on|180006|104857600|7440000000000000001|false\n", stderr=""
            )
        if "test -f /probe/" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_basebackup" in cmd:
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
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    mock_usage = create_autospec(
        shutil.disk_usage,
        return_value=_DiskUsage(total=500 * 1024**3, used=10 * 1024**3, free=490 * 1024**3),
    )

    res = pg_lib.run_backup(
        base_dir=base_dir,
        pg_container="pg-1",
        mode="full",
        tag="eio-resilient",
        retain_full_count=2,
        min_free_gb=0,
        now=now,
        run_fn=create_autospec(subprocess.run, side_effect=_fake_docker_ok),
        disk_usage_fn=mock_usage,
    )
    assert res["verified"] is True
    assert res["prune"]["pruned_ids"] == []
    # Neither full-2 (EIO-damaged) nor full-1/incr-1 (older valid chain) was deleted!
    assert (base_dir / "full-1").is_dir()
    assert (base_dir / "incr-1").is_dir()
    assert (base_dir / "full-2").is_dir()
    assert (base_dir / pg_lib.META_DIRNAME / "full-2.json").is_file()
    assert any(
        "prune_damaged_full_not_counted:full-2" in w and str(bad_manifest) in w and "OSError" in w
        for w in res["prune"]["warnings"]
    )

    # Also verify OSError during manifest content read (compute_file_sha256) is caught cleanly with path in warning
    monkeypatch.setattr(Path, "stat", orig_path_stat)
    orig_sha = pg_lib.compute_file_sha256

    def _eio_sha(path: Path) -> str:
        if path.resolve(strict=False) == bad_manifest:
            raise OSError(errno.EIO, "Input/output error", str(path))
        return orig_sha(path)

    monkeypatch.setattr(pg_lib, "compute_file_sha256", _eio_sha)
    prune_stats = pg_lib.prune_expired_backups(base_dir, retain_full_count=2, now=now)
    assert prune_stats["pruned_ids"] == []
    assert (base_dir / "full-1").is_dir()
    assert (base_dir / "full-2").is_dir()
    assert any(
        "prune_damaged_full_not_counted:full-2" in w and str(bad_manifest) in w and "OSError" in w
        for w in prune_stats["warnings"]
    )


def test_safe_child_path_rejects_traversal(tmp_path: Path) -> None:
    with pytest.raises(pg_lib.BackupChainError, match="Unsafe backup_id"):
        pg_lib.safe_child_path(tmp_path, "../escape")
    with pytest.raises(pg_lib.BackupChainError, match="Unsafe backup_id"):
        pg_lib.safe_child_path(tmp_path, "sub/dir")


# ---------------------------------------------------------------------------
# 3. Restore Safety Guards: Isolated Restore Root, Mount Sources, Exclusive Temp Volume, Cleanup Verification
# ---------------------------------------------------------------------------


def test_validate_restore_targets_refuses_prod_mounts_subpaths_and_containers(tmp_path: Path) -> None:
    # Shared library MUST NOT hardcode Everflow production container or volume names
    assert not any("dalton-langalpha" in c for c in pg_lib.DEFAULT_FORBIDDEN_CONTAINER_NAMES)
    assert not any("dalton-langalpha" in v for v in pg_lib.DEFAULT_FORBIDDEN_VOLUME_NAMES)
    assert not any("langalpha" in v for v in pg_lib.DEFAULT_FORBIDDEN_VOLUME_NAMES)

    base_dir = tmp_path / "pg-base"
    base_dir.mkdir()
    restore_root = tmp_path / "pg-restore"
    prod_vol_path = tmp_path / "docker-volumes" / "myproj_postgresql-data" / "_data"
    prod_bind_path = tmp_path / "prod-bind-pgdata"

    # Dynamically discovered live container name rejected
    with pytest.raises(pg_lib.RestoreSafetyError, match="生产容器"):
        pg_lib.validate_restore_targets(
            restore_root=restore_root,
            output_dir=restore_root / "restore-1",
            container_name="myproj-postgres-1",
            base_dir=base_dir,
            forbidden_containers=["myproj-postgres-1"],
        )

    # Generic postgres container name rejected
    with pytest.raises(pg_lib.RestoreSafetyError, match="生产容器"):
        pg_lib.validate_restore_targets(
            restore_root=restore_root,
            output_dir=restore_root / "restore-1",
            container_name="postgres",
            base_dir=base_dir,
        )

    # Dynamically discovered or suffixed postgres volume name rejected
    with pytest.raises(pg_lib.RestoreSafetyError, match="生产数据卷"):
        pg_lib.validate_restore_targets(
            restore_root=restore_root,
            output_dir=restore_root / "restore-1",
            container_name="dalton-pg-restore-safe",
            volume_name="myproj_postgresql-data",
            base_dir=base_dir,
            forbidden_volumes=["myproj_postgresql-data"],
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


def test_run_restore_bind_mount_only_tilde_rejection_and_nofollow_locks(tmp_path: Path) -> None:
    base_dir = tmp_path / "pg-base"
    restore_root = tmp_path / "pg-restore"
    _make_record(
        base_dir,
        backup_id="full-1",
        kind="full",
        completed_at=dt.datetime(2026, 11, 30, 9, 30, 0, tzinfo=dt.timezone.utc),
        size_bytes=1024 * 1024,
    )
    mock_usage_ok = create_autospec(
        shutil.disk_usage,
        return_value=_DiskUsage(total=500 * 1024**3, used=10 * 1024**3, free=490 * 1024**3),
    )

    # 1. Literal ~ paths MUST be refused before any docker or disk access
    with pytest.raises(pg_lib.RestoreSafetyError, match="~"):
        pg_lib.run_restore(
            base_dir=Path("~/pg-base"),
            restore_root=restore_root,
            run_fn=create_autospec(subprocess.run),
            disk_usage_fn=mock_usage_ok,
        )
    with pytest.raises(pg_lib.RestoreSafetyError, match="~"):
        pg_lib.run_restore(
            base_dir=base_dir,
            restore_root=Path("~/pg-restore"),
            run_fn=create_autospec(subprocess.run),
            disk_usage_fn=mock_usage_ok,
        )

    def _run_healthy_inspect_no_bind(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "ps", "-a"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="dalton-langalpha-postgres-1\n", stderr="")
        if cmd[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="dalton-langalpha-postgres-1|dalton-postgres:18-pgvector|postgres\n", stderr=""
            )
        if cmd[:3] == ["docker", "volume", "ls"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="langalpha-postgresql-data\n", stderr="")
        if cmd[:3] == ["docker", "inspect", "-f"] and "{{.State.Running}}" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="volume|langalpha-postgresql-data|/var/lib/docker/vol\n", stderr="")
        if cmd[:3] == ["docker", "volume", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="/var/lib/docker/vol\n", stderr="")
        if "test -f " in " ".join(cmd) and "/probe/" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="bind mount unavailable")
        raise AssertionError(f"Should NOT attempt volume creation or further cmds: {cmd}")

    # 2. Missing archive .pg-basebackup.lock -> refused BEFORE creating restore_root!
    (base_dir / pg_lib.LOCK_FILENAME).unlink()
    with pytest.raises(pg_lib.RestoreSafetyError, match="锁文件"):
        pg_lib.run_restore(
            base_dir=base_dir,
            restore_root=restore_root,
            source_pg_container="dalton-langalpha-postgres-1",
            run_fn=create_autospec(subprocess.run, side_effect=_run_healthy_inspect_no_bind),
            disk_usage_fn=mock_usage_ok,
        )
    assert not restore_root.exists()

    # 3. Symlink archive .pg-basebackup.lock -> refused via O_NOFOLLOW BEFORE creating restore_root!
    decoy = tmp_path / "decoy.lock"
    decoy.write_text("", encoding="utf-8")
    (base_dir / pg_lib.LOCK_FILENAME).symlink_to(decoy)
    with pytest.raises(pg_lib.RestoreSafetyError, match="锁文件"):
        pg_lib.run_restore(
            base_dir=base_dir,
            restore_root=restore_root,
            source_pg_container="dalton-langalpha-postgres-1",
            run_fn=create_autospec(subprocess.run, side_effect=_run_healthy_inspect_no_bind),
            disk_usage_fn=mock_usage_ok,
        )
    assert not restore_root.exists()
    (base_dir / pg_lib.LOCK_FILENAME).unlink()
    (base_dir / pg_lib.LOCK_FILENAME).write_text("", encoding="utf-8")

    # 4. Symlink restore_root/.pg-basebackup.lock -> refused via O_NOFOLLOW!
    restore_root.mkdir()
    (restore_root / pg_lib.LOCK_FILENAME).symlink_to(decoy)
    with pytest.raises(pg_lib.RestoreSafetyError, match="锁文件"):
        pg_lib.run_restore(
            base_dir=base_dir,
            restore_root=restore_root,
            source_pg_container="dalton-langalpha-postgres-1",
            run_fn=create_autospec(subprocess.run, side_effect=_run_healthy_inspect_no_bind),
            disk_usage_fn=mock_usage_ok,
        )
    (restore_root / pg_lib.LOCK_FILENAME).unlink()

    # 5. Bind mount unavailable -> MUST fail with Colima / another-machine guidance (NO Docker volume copy!)
    with pytest.raises(pg_lib.BackupError, match="Colima"):
        pg_lib.run_restore(
            base_dir=base_dir,
            restore_root=restore_root,
            source_pg_container="dalton-langalpha-postgres-1",
            run_fn=create_autospec(subprocess.run, side_effect=_run_healthy_inspect_no_bind),
            disk_usage_fn=mock_usage_ok,
        )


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
        if cmd[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="dalton-langalpha-postgres-1|dalton-postgres:18-pgvector|postgres\n", stderr=""
            )
        if cmd[:3] == ["docker", "volume", "ls"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="langalpha-postgresql-data\n", stderr="")
        if cmd[:3] == ["docker", "inspect", "-f"] and "{{.State.Running}}" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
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
            source_pg_container="dalton-langalpha-postgres-1",
            cleanup=True,
            run_fn=mock_run_preflight,
            disk_usage_fn=mock_usage_low,
        )
    assert not restore_root.exists()

    # 2) Full mocked restore with --cleanup where docker rm -f -v fails -> cleaned_up must be False,
    #    lock lives inside restore_root, and base_dir stays read-only!
    rm_cmds: list[list[str]] = []

    def _fake_run_cleanup_fail(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "ps", "-a"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="dalton-langalpha-postgres-1\n", stderr="")
        if cmd[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="dalton-langalpha-postgres-1|dalton-postgres:18-pgvector|postgres\n", stderr=""
            )
        if cmd[:3] == ["docker", "volume", "ls"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="langalpha-postgresql-data\n", stderr="")
        if cmd[:3] == ["docker", "inspect", "-f"] and "{{.State.Running}}" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if cmd[:3] == ["docker", "inspect", "-f"] and "Mounts" in cmd[3]:
            return subprocess.CompletedProcess(cmd, 0, stdout="volume|langalpha-postgresql-data|/var/lib/docker/vol\n", stderr="")
        if cmd[:3] == ["docker", "volume", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="/var/lib/docker/vol\n", stderr="")
        if "test -f " in " ".join(cmd) and "/probe/" in " ".join(cmd):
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
        if cmd[:2] == ["docker", "exec"]:
            sql = cmd[-1]
            if "pg_is_in_recovery" in sql:
                return subprocess.CompletedProcess(cmd, 0, stdout="ready|1\n", stderr="")
            if "FROM pg_class" in sql:
                return subprocess.CompletedProcess(cmd, 0, stdout="users\n", stderr="")
            if "SELECT count(*)" in sql:
                return subprocess.CompletedProcess(cmd, 0, stdout="42\n", stderr="")
        if cmd[:2] == ["docker", "rm"]:
            rm_cmds.append(list(cmd))
            assert cmd == ["docker", "rm", "-f", "-v", "cid-abc123456"]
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
        source_pg_container="dalton-langalpha-postgres-1",
        cleanup=True,
        run_fn=mock_run_cf,
        disk_usage_fn=mock_usage_ok,
    )
    assert res["container_id"] == "cid-abc123456"
    assert len(rm_cmds) == 1
    assert res["cleaned_up"] is False
    assert res["cleanup_results"]["container"]["removed"] is False
    assert res["cleanup_results"]["combined_dir"]["removed"] is True
    assert not Path(res["combined_dir"]).exists()
    # Lock file placed in validated restore_root
    assert (restore_root / pg_lib.LOCK_FILENAME).is_file()


def test_run_restore_fail_closed_zero_writes_same_fs_and_verify_failure_cleanup(tmp_path: Path) -> None:
    base_dir = tmp_path / "pg-base"
    restore_root = tmp_path / "pg-restore"
    _make_record(
        base_dir,
        backup_id="full-1",
        kind="full",
        completed_at=dt.datetime(2026, 11, 30, 9, 30, 0, tzinfo=dt.timezone.utc),
        size_bytes=1024 * 1024,
    )
    mock_usage_ok = create_autospec(
        shutil.disk_usage,
        return_value=_DiskUsage(total=500 * 1024**3, used=10 * 1024**3, free=490 * 1024**3),
    )

    # 1. docker inspect failure -> RestoreSafetyError, ZERO writes!
    def _run_inspect_fail(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "ps", "-a"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="custom-pg-1\n", stderr="")
        if cmd[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="custom-pg-1|postgres:18|postgres\n", stderr="")
        if cmd[:3] == ["docker", "volume", "ls"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["docker", "inspect", "-f"] and "{{.State.Running}}" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="docker daemon error")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    with pytest.raises(pg_lib.RestoreSafetyError, match="挂载配置"):
        pg_lib.run_restore(
            base_dir=base_dir,
            restore_root=restore_root,
            source_pg_container="custom-pg-1",
            run_fn=create_autospec(subprocess.run, side_effect=_run_inspect_fail),
            disk_usage_fn=mock_usage_ok,
        )
    assert not restore_root.exists()

    # 2. Empty mount list from docker inspect -> RestoreSafetyError, ZERO writes!
    def _run_empty_mounts(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "ps", "-a"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="custom-pg-1\n", stderr="")
        if cmd[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="custom-pg-1|postgres:18|postgres\n", stderr="")
        if cmd[:3] == ["docker", "volume", "ls"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["docker", "inspect", "-f"] and "{{.State.Running}}" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="\n", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    with pytest.raises(pg_lib.RestoreSafetyError, match="空挂载列表"):
        pg_lib.run_restore(
            base_dir=base_dir,
            restore_root=restore_root,
            source_pg_container="custom-pg-1",
            run_fn=create_autospec(subprocess.run, side_effect=_run_empty_mounts),
            disk_usage_fn=mock_usage_ok,
        )
    assert not restore_root.exists()

    # 3. No running postgres container found -> RestoreSafetyError, ZERO writes!
    def _run_no_live_pg(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "ps", "-a"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["docker", "volume", "ls"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    with pytest.raises(pg_lib.RestoreSafetyError, match="未找到正在运行的 PostgreSQL 容器"):
        pg_lib.run_restore(
            base_dir=base_dir,
            restore_root=restore_root,
            run_fn=create_autospec(subprocess.run, side_effect=_run_no_live_pg),
            disk_usage_fn=mock_usage_ok,
        )
    assert not restore_root.exists()

    # 3b. Two Compose projects on same host: passing --source-pg-container proj-a-pg MUST STILL protect proj-b-pg's bind mount!
    proj_a_data = tmp_path / "proj-a-pgdata"
    proj_b_data = tmp_path / "proj-b-pgdata"
    proj_a_data.mkdir()
    proj_b_data.mkdir()

    def _run_two_projects(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "ps", "-a"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="proj-a-pg\nproj-b-pg\n", stderr="")
        if cmd[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="proj-a-pg|dalton-postgres:18-pgvector|postgres\nproj-b-pg|postgres:18|postgres\n",
                stderr="",
            )
        if cmd[:3] == ["docker", "volume", "ls"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["docker", "inspect", "-f"] and "{{.State.Running}}" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if cmd[:2] == ["docker", "inspect"] and cmd[-1] == "proj-a-pg":
            return subprocess.CompletedProcess(cmd, 0, stdout=f"bind||{proj_a_data}\n", stderr="")
        if cmd[:2] == ["docker", "inspect"] and cmd[-1] == "proj-b-pg":
            return subprocess.CompletedProcess(cmd, 0, stdout=f"bind||{proj_b_data}\n", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    with pytest.raises(pg_lib.RestoreSafetyError, match="生产容器挂载路径"):
        pg_lib.run_restore(
            base_dir=base_dir,
            restore_root=proj_b_data / "nested-restore",
            source_pg_container="proj-a-pg",
            run_fn=create_autospec(subprocess.run, side_effect=_run_two_projects),
            disk_usage_fn=mock_usage_ok,
        )
    assert not list(proj_b_data.iterdir())

    # 4. restore_root on different filesystem (st_dev mismatch vs base_dir) -> RestoreSafetyError, ZERO writes!
    other_root = tmp_path / "other-fs-restore"
    other_root.mkdir()
    _FakeStat = namedtuple("_FakeStat", ["st_dev"])

    def _diff_dev_stat(p: Path) -> Any:
        return _FakeStat(st_dev=999 if p.resolve() == other_root.resolve() else 111)

    mock_stat = create_autospec(os.stat, side_effect=_diff_dev_stat)
    with pytest.raises(pg_lib.RestoreSafetyError, match="同一文件系统"):
        pg_lib.run_restore(
            base_dir=base_dir,
            restore_root=other_root,
            source_pg_container="custom-pg-1",
            run_fn=create_autospec(subprocess.run),
            disk_usage_fn=mock_usage_ok,
            stat_fn=mock_stat,
        )
    assert not list(other_root.iterdir())

    # 5. base_dir pointing at a production bind mount -> RestoreSafetyError BEFORE writing anything!
    prod_pgdata = tmp_path / "prod-pgdata"
    prod_pgdata.mkdir()

    def _run_prod_bind(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "ps", "-a"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="custom-pg-1\n", stderr="")
        if cmd[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="custom-pg-1|postgres:18|postgres\n", stderr="")
        if cmd[:3] == ["docker", "volume", "ls"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["docker", "inspect", "-f"] and "{{.State.Running}}" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"bind||{prod_pgdata}\n", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    with pytest.raises(pg_lib.RestoreSafetyError, match="备份根目录与生产"):
        pg_lib.run_restore(
            base_dir=prod_pgdata,
            restore_root=restore_root,
            source_pg_container="custom-pg-1",
            run_fn=create_autospec(subprocess.run, side_effect=_run_prod_bind),
            disk_usage_fn=mock_usage_ok,
        )
    assert not list(prod_pgdata.iterdir())
    assert not restore_root.exists()

    # 6. pg_verifybackup fails AFTER pg_combinebackup -> combined_dir MUST be cleaned up by finally!
    created_sub: list[Path] = []

    def _run_verify_fails(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "ps", "-a"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="custom-pg-1\n", stderr="")
        if cmd[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="custom-pg-1|postgres:18|postgres\n", stderr="")
        if cmd[:3] == ["docker", "volume", "ls"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["docker", "inspect", "-f"] and "{{.State.Running}}" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"bind||{prod_pgdata}\n", stderr="")
        if "test -f " in " ".join(cmd) and "/probe/" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_combinebackup" in cmd:
            o_idx = cmd.index("-o")
            sub = restore_root / cmd[o_idx + 1].removeprefix("/restore_root/")
            sub.mkdir(parents=True, exist_ok=True)
            (sub / "PG_VERSION").write_text("18\n", encoding="utf-8")
            created_sub.append(sub)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_verifybackup" in cmd:
            # Source backups (/backups/full-1) pass; combined output (/backups/restore-*) fails!
            if cmd[-1].startswith("/backups/restore-"):
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="corrupt combined backup")
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    with pytest.raises(pg_lib.BackupError, match="pg_verifybackup failed"):
        pg_lib.run_restore(
            base_dir=base_dir,
            restore_root=restore_root,
            source_pg_container="custom-pg-1",
            run_fn=create_autospec(subprocess.run, side_effect=_run_verify_fails),
            disk_usage_fn=mock_usage_ok,
        )
    assert len(created_sub) == 1
    assert not created_sub[0].exists()

    # 7. Manual cleanup text quotes paths with spaces, reuses container-root rm, uses docker rm -f -v, and includes DB-only positioning note
    report = pg_lib.format_restore_text_report(
        {
            "target_backup_id": "incr-1",
            "chain": ["full-1", "incr-1"],
            "combined_dir": "/Volumes/My SSD/backups/pg-restore/restore 1",
            "container_name": "dalton-pg-restore-1",
            "container_id": "cid-123",
            "docker_image": "dalton-postgres:18-pgvector",
            "run_record": "/Volumes/My SSD/backups/pg-restore/.runs/tok1.json",
            "cleaned_up": False,
            "cleanup_requested": False,
            "tables": [],
        }
    )
    assert "docker rm -f -v cid-123" in report
    assert "docker run --rm --user 0:0 -v '/Volumes/My SSD/backups/pg-restore:/restore_root' --entrypoint rm dalton-postgres:18-pgvector -rf '/restore_root/restore 1'" in report
    assert "rm -f -- '/Volumes/My SSD/backups/pg-restore/.runs/tok1.json'" in report
    assert "docker volume rm" not in report
    assert "仅包含 PostgreSQL 数据库" in report
    assert "数据库 + 对象存储" in report


def test_run_restore_excludes_verified_tool_restore_container_and_protects_compose_project(tmp_path: Path) -> None:
    """Reproduces the remote drill failure: a previous restore container left running under restore_root
    MUST be excluded from forbidden mounts ONLY when BOTH its Docker label AND on-disk run record match,
    while a spoofed label or Compose project container remains strictly protected.
    """
    base_dir = tmp_path / "pg-base"
    restore_root = tmp_path / "pg-restore"
    _make_record(
        base_dir,
        backup_id="full-1",
        kind="full",
        completed_at=dt.datetime(2026, 11, 30, 9, 30, 0, tzinfo=dt.timezone.utc),
        size_bytes=1024 * 1024,
    )
    mock_usage_ok = create_autospec(
        shutil.disk_usage,
        return_value=_DiskUsage(total=500 * 1024**3, used=10 * 1024**3, free=490 * 1024**3),
    )

    # Track containers created during runs to simulate real Docker state across consecutive restores
    live_restore_containers: dict[str, dict[str, str]] = {}
    rm_calls: list[list[str]] = []
    next_cid_num = [1]

    def _sim_docker(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "ps", "-a"]:
            if any("com.docker.compose.project=myproj" in tok for tok in cmd):
                return subprocess.CompletedProcess(cmd, 0, stdout="src-pg-1\n", stderr="")
            names = ["src-pg-1", *live_restore_containers.keys()]
            return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(names) + "\n", stderr="")
        if cmd[:2] == ["docker", "ps"]:
            lines = ["src-pg-1|dalton-postgres:18-pgvector|postgres"]
            for cname in live_restore_containers:
                lines.append(f"{cname}|dalton-postgres:18-pgvector|")
            return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(lines) + "\n", stderr="")
        if cmd[:3] == ["docker", "volume", "ls"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="myproj_pgdata\n", stderr="")
        if cmd[:3] == ["docker", "volume", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="/var/lib/docker/volumes/myproj_pgdata/_data\n", stderr="")
        if cmd[:3] == ["docker", "inspect", "-f"]:
            fmt = cmd[3]
            target = cmd[4]
            if "{{.State.Running}}" in fmt:
                return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
            if "{{.Id}}|" in fmt:
                if target in live_restore_containers:
                    info = live_restore_containers[target]
                    return subprocess.CompletedProcess(cmd, 0, stdout=f"{info['id']}|{info['label']}\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="src-cid-000|\n", stderr="")
            if "Mounts" in fmt:
                if target == "src-pg-1":
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout="volume|myproj_pgdata|/var/lib/docker/volumes/myproj_pgdata/_data\n", stderr=""
                    )
                if target in live_restore_containers:
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout=f"bind||{live_restore_containers[target]['mount']}\n", stderr=""
                    )
        if "test -f " in " ".join(cmd) and "/probe/" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_combinebackup" in cmd:
            o_idx = cmd.index("-o")
            sub = restore_root / cmd[o_idx + 1].removeprefix("/restore_root/")
            sub.mkdir(parents=True, exist_ok=True)
            (sub / "PG_VERSION").write_text("18\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_verifybackup" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")
        if cmd[:2] == ["docker", "create"]:
            cname = cmd[cmd.index("--name") + 1]
            lbl = cmd[cmd.index("--label") + 1].split("=", 1)[1]
            mnt = cmd[cmd.index("-v") + 1].split(":", 1)[0]
            cid = f"cid-restore-{next_cid_num[0]:04d}"
            next_cid_num[0] += 1
            live_restore_containers[cname] = {"id": cid, "label": lbl, "mount": mnt}
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{cid}\n", stderr="")
        if cmd[:2] == ["docker", "start"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{cmd[2]}\n", stderr="")
        if cmd[:2] == ["docker", "exec"]:
            sql = cmd[-1]
            if "pg_is_in_recovery" in sql:
                return subprocess.CompletedProcess(cmd, 0, stdout="ready|1\n", stderr="")
            if "FROM pg_class" in sql:
                return subprocess.CompletedProcess(cmd, 0, stdout="drill_items\n", stderr="")
            if "SELECT count(*)" in sql:
                return subprocess.CompletedProcess(cmd, 0, stdout="4\n", stderr="")
        if cmd[:2] == ["docker", "rm"]:
            rm_calls.append(list(cmd))
            target_cid = cmd[-1]
            for cname, info in list(live_restore_containers.items()):
                if info["id"] == target_cid:
                    del live_restore_containers[cname]
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{target_cid}\n", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    # Step A: Restore #1 WITHOUT --cleanup (leaves container running + writes .runs/<tok1>.json)
    res1 = pg_lib.run_restore(
        base_dir=base_dir,
        restore_root=restore_root,
        source_pg_container="src-pg-1",
        compose_project="myproj",
        container_name="drill-keep-1",
        cleanup=False,
        run_fn=create_autospec(subprocess.run, side_effect=_sim_docker),
        disk_usage_fn=mock_usage_ok,
    )
    assert res1["cleaned_up"] is False
    assert Path(res1["run_record"]).is_file()
    assert "仅包含 PostgreSQL 数据库" in res1["scope_note"]
    assert "drill-keep-1" in live_restore_containers

    # Step B: Restore #2 WITH --cleanup while drill-keep-1 is STILL running -> MUST SUCCEED!
    res2 = pg_lib.run_restore(
        base_dir=base_dir,
        restore_root=restore_root,
        source_pg_container="src-pg-1",
        compose_project="myproj",
        container_name="drill-clean-2",
        cleanup=True,
        run_fn=create_autospec(subprocess.run, side_effect=_sim_docker),
        disk_usage_fn=mock_usage_ok,
    )
    assert res2["cleaned_up"] is True
    assert not Path(res2["combined_dir"]).exists()
    assert not Path(res2["run_record"]).exists()
    # Restore #1's container, directory, and run record remain untouched!
    assert "drill-keep-1" in live_restore_containers
    assert Path(res1["combined_dir"]).is_dir()
    assert Path(res1["run_record"]).is_file()
    assert rm_calls == [["docker", "rm", "-f", "-v", res2["container_id"]]]

    # Step C: Spoofed container carrying a fake dalton.pg_restore_run label (NO matching run record on disk)
    #         MUST remain protected and block restore into its mounted restore_root!
    live_restore_containers["spoofed-pg"] = {
        "id": "cid-spoof-9999",
        "label": "forged-token-not-on-disk",
        "mount": str(restore_root / "spoofed-sub"),
    }
    with pytest.raises(pg_lib.RestoreSafetyError, match="生产容器挂载路径"):
        pg_lib.run_restore(
            base_dir=base_dir,
            restore_root=restore_root,
            source_pg_container="src-pg-1",
            compose_project="myproj",
            container_name="drill-blocked-3",
            cleanup=True,
            run_fn=create_autospec(subprocess.run, side_effect=_sim_docker),
            disk_usage_fn=mock_usage_ok,
        )
    del live_restore_containers["spoofed-pg"]

    # Step D: Prefix-only container ID MUST NOT match (requires exact full container ID equality)!
    full_64_cid = "a" * 64
    prefix_token = "11223344556677889900aabbccddeeff"
    pg_lib.atomic_write_json(
        restore_root / pg_lib.RESTORE_RUNS_DIRNAME / f"{prefix_token}.json",
        {
            "run_token": prefix_token,
            "container_id": full_64_cid[:12],  # prefix only!
            "container_name": "prefix-mismatch-pg",
            "combined_dir": str(restore_root / "prefix-sub"),
        },
    )
    live_restore_containers["prefix-mismatch-pg"] = {
        "id": full_64_cid,
        "label": prefix_token,
        "mount": str(restore_root / "prefix-sub"),
    }
    with pytest.raises(pg_lib.RestoreSafetyError, match="生产容器挂载路径"):
        pg_lib.run_restore(
            base_dir=base_dir,
            restore_root=restore_root,
            source_pg_container="src-pg-1",
            compose_project="myproj",
            container_name="drill-blocked-prefix",
            cleanup=True,
            run_fn=create_autospec(subprocess.run, side_effect=_sim_docker),
            disk_usage_fn=mock_usage_ok,
        )
    del live_restore_containers["prefix-mismatch-pg"]
    (restore_root / pg_lib.RESTORE_RUNS_DIRNAME / f"{prefix_token}.json").unlink()

    # Step E: Concurrent drill writes its .runs/<token>.json AFTER run_restore starts (during docker ps)
    #         -> on-demand lookup by label MUST recognize it and succeed!
    conc_token = "fedcba98765432100123456789abcdef"
    conc_cid = "b" * 64

    def _sim_docker_with_late_drill(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["docker", "ps"] and "status=running" in cmd:
            # Simulate another drill launching & persisting its run record concurrently right before ps returns
            pg_lib.atomic_write_json(
                restore_root / pg_lib.RESTORE_RUNS_DIRNAME / f"{conc_token}.json",
                {
                    "run_token": conc_token,
                    "container_id": conc_cid,
                    "container_name": "concurrent-drill-pg",
                    "combined_dir": str(restore_root / "conc-sub"),
                },
            )
            live_restore_containers["concurrent-drill-pg"] = {
                "id": conc_cid,
                "label": conc_token,
                "mount": str(restore_root / "conc-sub"),
            }
        return _sim_docker(cmd, **kwargs)

    res3 = pg_lib.run_restore(
        base_dir=base_dir,
        restore_root=restore_root,
        source_pg_container="src-pg-1",
        compose_project="myproj",
        container_name="drill-concurrent-ok",
        cleanup=True,
        run_fn=create_autospec(subprocess.run, side_effect=_sim_docker_with_late_drill),
        disk_usage_fn=mock_usage_ok,
    )
    assert res3["cleaned_up"] is True

    # Step F: Read-only archive shared lock is acquired BEFORE chain validation & BEFORE creating restore_root.
    #         If the target backup disappears before lock acquisition, restore fails with ZERO disk writes at restore_root!
    fresh_restore_root = tmp_path / "pg-restore-fresh-never-created"
    with pytest.raises(pg_lib.BackupChainError, match="未找到指定备份"):
        pg_lib.run_restore(
            base_dir=base_dir,
            restore_root=fresh_restore_root,
            target_id="incr-pruned-before-lock",
            source_pg_container="src-pg-1",
            compose_project="myproj",
            cleanup=True,
            run_fn=create_autospec(subprocess.run, side_effect=_sim_docker),
            disk_usage_fn=mock_usage_ok,
        )
    assert not fresh_restore_root.exists()


def test_run_backup_prunes_before_space_check_uses_1_2x_estimate_and_reports_manual_chains(tmp_path: Path) -> None:
    utc = dt.timezone.utc
    now = dt.datetime(2026, 11, 28, 9, 30, 0, tzinfo=utc)
    base_dir = tmp_path / "pg-base"

    # 1. Dynamic space estimation: full -> last full * 1.2, incremental -> last incremental * 1.2, fallback -> cluster * 1.2
    rec_full = _make_record(
        base_dir,
        backup_id="full-1",
        kind="full",
        completed_at=now - dt.timedelta(days=21),
        size_bytes=32 * 1024**3,
    )
    rec_incr = _make_record(
        base_dir,
        backup_id="incr-1",
        kind="incremental",
        completed_at=now - dt.timedelta(days=20),
        chain_full_id="full-1",
        parent_id="full-1",
        size_bytes=500 * 1024**2,
    )
    # Without history -> uses cluster size * 1.2
    assert pg_lib.compute_required_free_bytes(kind="full", records=[], cluster_size_bytes=10 * 1024**3) == math.ceil(
        10 * 1024**3 * 1.2
    )
    assert pg_lib.compute_required_free_bytes(
        kind="incremental", records=[], cluster_size_bytes=10 * 1024**3
    ) == math.ceil(10 * 1024**3 * 1.2)
    # With history -> full uses last full * 1.2; incremental uses last incremental * 1.2
    assert pg_lib.compute_required_free_bytes(
        kind="full", records=[rec_full, rec_incr], cluster_size_bytes=10 * 1024**3
    ) == math.ceil(32 * 1024**3 * 1.2)
    assert pg_lib.compute_required_free_bytes(
        kind="incremental", records=[rec_full, rec_incr], cluster_size_bytes=32 * 1024**3
    ) == math.ceil(500 * 1024**2 * 1.2)

    # 2. Prune-first recovers tight disk: 3 fulls exist (retain_full_count=2), disk is tight until full-1 is pruned!
    _make_record(
        base_dir,
        backup_id="full-2",
        kind="full",
        completed_at=now - dt.timedelta(days=14),
        size_bytes=2 * 1024**3,
    )
    _make_record(
        base_dir,
        backup_id="full-3",
        kind="full",
        completed_at=now - dt.timedelta(days=1),
        size_bytes=2 * 1024**3,
    )

    def _dynamic_disk_usage(_p: Path) -> _DiskUsage:
        # Tight (100 MiB free) while expired full-1 is still on disk; roomy (5 GiB free) once pruned!
        if (base_dir / "full-1").exists():
            return _DiskUsage(total=500 * 1024**3, used=499 * 1024**3, free=100 * 1024**2)
        return _DiskUsage(total=500 * 1024**3, used=495 * 1024**3, free=5 * 1024**3)

    def _fake_docker_backup(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "inspect", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="dalton-postgres:18-pgvector\n", stderr="")
        if cmd[:2] == ["docker", "exec"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="on|180006|2147483648|7440000000000000001|false\n", stderr=""
            )
        if "test -f /probe/" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_basebackup" in cmd:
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
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    res = pg_lib.run_backup(
        base_dir=base_dir,
        pg_container="pg-1",
        mode="full",
        tag="tight-disk",
        retain_full_count=2,
        min_free_gb=0,
        now=now,
        run_fn=create_autospec(subprocess.run, side_effect=_fake_docker_backup),
        disk_usage_fn=create_autospec(shutil.disk_usage, side_effect=_dynamic_disk_usage),
    )
    assert res["verified"] is True
    assert "full-1" in res["prune"]["pre_pruned_ids"]
    assert not (base_dir / "full-1").exists()

    # 3. Still insufficient space after pre-backup prune -> fails with required, available, and manually deletable old chain!
    always_low_usage = create_autospec(
        shutil.disk_usage,
        return_value=_DiskUsage(total=500 * 1024**3, used=499 * 1024**3, free=10 * 1024**2),
    )
    with pytest.raises(pg_lib.InsufficientSpaceError) as exc_info:
        pg_lib.run_backup(
            base_dir=base_dir,
            pg_container="pg-1",
            mode="full",
            tag="no-space",
            retain_full_count=2,
            min_free_gb=0,
            now=now + dt.timedelta(hours=1),
            run_fn=create_autospec(subprocess.run, side_effect=_fake_docker_backup),
            disk_usage_fn=always_low_usage,
        )
    msg = str(exc_info.value)
    assert "现有可用" in msg
    assert "本次需要" in msg
    assert "可手动删除的旧链：" in msg
    manual_section = msg.split("可手动删除的旧链：", 1)[1]
    assert "full-3" in manual_section  # older of the 2 remaining chains is suggested; newest res['backup_id'] is NOT!
    assert res["backup_id"] not in manual_section

    # 4. Codex R5 high #2: when an incremental directory has missing metadata (unattributed),
    #    manual deletion hint MUST reuse the same protection check, report inability to confirm safe chains,
    #    and MUST NOT list potentially needed parent chains (full-3 or res['backup_id'])!
    orphan_incr_dir = base_dir / "incr-20261227-043000Z"
    orphan_incr_dir.mkdir(parents=True, exist_ok=True)
    (orphan_incr_dir / "backup_manifest").write_text('{"PostgreSQL-Backup-Manifest-Version": 2}\n', encoding="utf-8")

    with pytest.raises(pg_lib.InsufficientSpaceError) as exc_ambig:
        pg_lib.run_backup(
            base_dir=base_dir,
            pg_container="pg-1",
            mode="full",
            tag="no-space-orphan",
            retain_full_count=2,
            min_free_gb=0,
            now=now + dt.timedelta(hours=2),
            run_fn=create_autospec(subprocess.run, side_effect=_fake_docker_backup),
            disk_usage_fn=always_low_usage,
        )
    ambig_msg = str(exc_ambig.value)
    assert f"无法确认可以安全删除的链，请检查 {base_dir.resolve()}" in ambig_msg
    assert "可手动删除的旧链" not in ambig_msg
    assert pg_lib.describe_manual_deletable_chains(base_dir=base_dir) == ([], True)

    # 5. Attributed corrupt leaf metadata on full-3 also excludes full-3 from manual deletion hints!
    shutil.rmtree(orphan_incr_dir)
    bad_leaf = _make_record(
        base_dir,
        backup_id="incr-3-bad",
        kind="incremental",
        completed_at=now - dt.timedelta(hours=12),
        chain_full_id="full-3",
        parent_id="full-3",
    )
    bad_payload = bad_leaf.to_dict()
    bad_payload["verified"] = "not-a-bool"
    (base_dir / pg_lib.META_DIRNAME / "incr-3-bad.json").write_text(json.dumps(bad_payload), encoding="utf-8")
    chains, unsafe = pg_lib.describe_manual_deletable_chains(base_dir=base_dir)
    assert chains == []
    assert unsafe is True


def test_run_restore_verifies_every_source_backup_before_combine_and_stops_on_corruption(tmp_path: Path) -> None:
    """Codex R5 high #3: restore MUST run pg_verifybackup on EVERY source backup link in the chain
    (full -> incr-1 -> incr-2) under the archive shared lock BEFORE creating restore_root or calling
    pg_combinebackup, and stop immediately naming the corrupted link on failure.
    """
    utc = dt.timezone.utc
    t0 = dt.datetime(2026, 11, 30, 9, 30, 0, tzinfo=utc)
    base_dir = tmp_path / "pg-base"
    _make_record(base_dir, backup_id="full-1", kind="full", completed_at=t0, size_bytes=1024 * 1024)
    _make_record(
        base_dir,
        backup_id="incr-1",
        kind="incremental",
        completed_at=t0 + dt.timedelta(days=1),
        chain_full_id="full-1",
        parent_id="full-1",
        size_bytes=256 * 1024,
    )
    _make_record(
        base_dir,
        backup_id="incr-2",
        kind="incremental",
        completed_at=t0 + dt.timedelta(days=2),
        chain_full_id="full-1",
        parent_id="incr-1",
        size_bytes=256 * 1024,
    )
    mock_usage_ok = create_autospec(
        shutil.disk_usage,
        return_value=_DiskUsage(total=500 * 1024**3, used=10 * 1024**3, free=490 * 1024**3),
    )

    # Part A: Happy path verifies full-1, incr-1, incr-2 in order BEFORE pg_combinebackup,
    #         then verifies the combined output AFTER pg_combinebackup.
    restore_root_ok = tmp_path / "pg-restore-ok"
    events: list[str] = []

    def _sim_docker_track(cmd: list[str], *, fail_verify_target: str | None = None) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "ps", "-a"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="src-pg-1\n", stderr="")
        if cmd[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="src-pg-1|dalton-postgres:18-pgvector|postgres\n", stderr="")
        if cmd[:3] == ["docker", "volume", "ls"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="proj_pgdata\n", stderr="")
        if cmd[:3] == ["docker", "volume", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="/var/lib/docker/volumes/proj_pgdata/_data\n", stderr="")
        if cmd[:3] == ["docker", "inspect", "-f"]:
            fmt = cmd[3]
            if "{{.State.Running}}" in fmt:
                return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
            if "{{.Id}}|" in fmt:
                return subprocess.CompletedProcess(cmd, 0, stdout="src-cid-1|\n", stderr="")
            if "Mounts" in fmt:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="volume|proj_pgdata|/var/lib/docker/volumes/proj_pgdata/_data\n", stderr=""
                )
        if "test -f " in " ".join(cmd) and "/probe/" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_verifybackup" in cmd:
            target_arg = cmd[-1]
            events.append(f"verify:{target_arg}")
            if fail_verify_target and target_arg == fail_verify_target:
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="", stderr="pg_verifybackup: error: checksum mismatch in file \"base/16384/12345\""
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="backup successfully verified\n", stderr="")
        if "pg_combinebackup" in cmd:
            events.append("combine")
            o_idx = cmd.index("-o")
            sub = restore_root_ok / cmd[o_idx + 1].removeprefix("/restore_root/")
            sub.mkdir(parents=True, exist_ok=True)
            (sub / "PG_VERSION").write_text("18\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["docker", "create"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="c" * 64 + "\n", stderr="")
        if cmd[:2] == ["docker", "start"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="c" * 64 + "\n", stderr="")
        if cmd[:2] == ["docker", "exec"]:
            sql = cmd[-1]
            if "pg_is_in_recovery" in sql:
                return subprocess.CompletedProcess(cmd, 0, stdout="ready|1\n", stderr="")
            if "FROM pg_class" in sql:
                return subprocess.CompletedProcess(cmd, 0, stdout="users\n", stderr="")
            if "SELECT count(*)" in sql:
                return subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")
        if cmd[:2] == ["docker", "rm"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="c" * 64 + "\n", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    res = pg_lib.run_restore(
        base_dir=base_dir,
        restore_root=restore_root_ok,
        target_id="incr-2",
        source_pg_container="src-pg-1",
        cleanup=True,
        run_fn=create_autospec(subprocess.run, side_effect=lambda cmd, **kw: _sim_docker_track(cmd)),
        disk_usage_fn=mock_usage_ok,
    )
    assert res["cleaned_up"] is True
    assert events[:4] == [
        "verify:/backups/full-1",
        "verify:/backups/incr-1",
        "verify:/backups/incr-2",
        "combine",
    ]
    assert len(events) == 5 and events[4].startswith("verify:/backups/restore-incr-2-")

    # Part B: Inject corrupted file in parent backup incr-1 -> pg_verifybackup fails on incr-1,
    #         stops immediately naming incr-1, NEVER invokes pg_combinebackup, and creates ZERO dirs at restore_root!
    restore_root_fail = tmp_path / "pg-restore-fail-never-created"
    events.clear()
    with pytest.raises(pg_lib.BackupChainError, match=r"源备份 incr-1 未通过 pg_verifybackup 完整校验"):
        pg_lib.run_restore(
            base_dir=base_dir,
            restore_root=restore_root_fail,
            target_id="incr-2",
            source_pg_container="src-pg-1",
            cleanup=True,
            run_fn=create_autospec(
                subprocess.run,
                side_effect=lambda cmd, **kw: _sim_docker_track(cmd, fail_verify_target="/backups/incr-1"),
            ),
            disk_usage_fn=mock_usage_ok,
        )
    assert events == ["verify:/backups/full-1", "verify:/backups/incr-1"]
    assert "combine" not in events
    assert not restore_root_fail.exists()


# ---------------------------------------------------------------------------
# 4. Backup System Identifier Check, --user uid:gid Ownership & Failure Handling
# ---------------------------------------------------------------------------


def test_run_backup_checks_system_identifier_tablespaces_verify_fail_and_host_uid_gid(tmp_path: Path) -> None:
    base_dir = tmp_path / "pg-base"
    expected_uid_gid = f"{os.getuid()}:{os.getgid()}"
    mock_usage = create_autospec(
        shutil.disk_usage,
        return_value=_DiskUsage(total=500 * 1024**3, used=10 * 1024**3, free=490 * 1024**3),
    )

    # 1. External tablespace in pg_tablespace (checked via SELECT EXISTS(...), even for edge-case names like ",")
    def _fake_run_ext_ts(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "inspect", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="dalton-postgres:18-pgvector\n", stderr="")
        if cmd[:2] == ["docker", "exec"]:
            sql = cmd[-1]
            if "json_agg" in sql:
                return subprocess.CompletedProcess(cmd, 0, stdout='[",", "archive_ts"]\n', stderr="")
            assert "EXISTS" in sql
            return subprocess.CompletedProcess(
                cmd, 0, stdout="on|180006|104857600|7440000000000000001|true\n", stderr=""
            )
        raise AssertionError(f"Should fail before calling {cmd}")

    with pytest.raises(pg_lib.BackupError, match="外置表空间.*archive_ts"):
        pg_lib.run_backup(
            base_dir=base_dir,
            pg_container="dalton-langalpha-postgres-1",
            mode="auto",
            tag="init",
            min_free_gb=1,
            now=dt.datetime(2026, 11, 30, 9, 30, 0, tzinfo=dt.timezone.utc),
            run_fn=create_autospec(subprocess.run, side_effect=_fake_run_ext_ts),
            disk_usage_fn=mock_usage,
        )

    # 2. Successful full backup records system_identifier + manifest_sha256 and passes -X stream + --user uid:gid
    def _fake_run_full(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "inspect", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="dalton-postgres:18-pgvector\n", stderr="")
        if cmd[:2] == ["docker", "exec"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="on|180006|104857600|7440000000000000001|false\n", stderr=""
            )
        if "test -f /probe/" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_basebackup" in cmd:
            assert "--user" in cmd and cmd[cmd.index("--user") + 1] == expected_uid_gid
            assert "-X" in cmd and cmd[cmd.index("-X") + 1] == "stream"
            assert not any(tok.startswith("--incremental=") for tok in cmd)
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
    assert len(res_full["manifest_sha256"]) == 64

    # 3. pg_verifybackup failure on incremental MUST NOT publish backup dir or meta json, and cleans staging!
    def _fake_run_verify_fail(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "inspect", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="dalton-postgres:18-pgvector\n", stderr="")
        if cmd[:2] == ["docker", "exec"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="on|180006|104857600|7440000000000000001|false\n", stderr=""
            )
        if "test -f /probe/" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_basebackup" in cmd:
            assert "-X" in cmd and cmd[cmd.index("-X") + 1] == "stream"
            assert f"--incremental=/backups/{res_full['backup_id']}/backup_manifest" in cmd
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
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="checksum mismatch in base/12345")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    with pytest.raises(pg_lib.BackupError, match="pg_verifybackup failed"):
        pg_lib.run_backup(
            base_dir=base_dir,
            pg_container="dalton-langalpha-postgres-1",
            mode="incremental",
            tag="bad-verify",
            min_free_gb=1,
            now=dt.datetime(2026, 12, 1, 9, 30, 0, tzinfo=dt.timezone.utc),
            run_fn=create_autospec(subprocess.run, side_effect=_fake_run_verify_fail),
            disk_usage_fn=mock_usage,
        )
    # Only the verified full backup exists; no unpublished incr dir or meta file; staging clean
    assert [r.backup_id for r in pg_lib.load_backup_records(base_dir)] == [res_full["backup_id"]]
    assert not list((base_dir / pg_lib.STAGING_DIRNAME).iterdir())
    status_after_fail = json.loads((base_dir / pg_lib.STATUS_FILENAME).read_text(encoding="utf-8"))
    assert status_after_fail["last_run_ok"] is False
    assert status_after_fail["latest_full"]["backup_id"] == res_full["backup_id"]

    # 3b. Auto mode falls back to full when pg_basebackup --incremental fails due to missing WAL summaries!
    basebackup_calls: list[list[str]] = []

    def _fake_run_missing_wal_summary(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "inspect", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="dalton-postgres:18-pgvector\n", stderr="")
        if cmd[:2] == ["docker", "exec"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="on|180006|104857600|7440000000000000001|false\n", stderr=""
            )
        if "test -f /probe/" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_basebackup" in cmd:
            basebackup_calls.append(list(cmd))
            if any(tok.startswith("--incremental=") for tok in cmd):
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout="",
                    stderr="pg_basebackup: error: WAL summaries are required on timeline 1 from 0/1000028 to 0/2000000",
                )
            d_idx = cmd.index("-D")
            stage_path = base_dir / cmd[d_idx + 1].removeprefix("/backups/")
            stage_path.mkdir(parents=True, exist_ok=True)
            (stage_path / "PG_VERSION").write_text("18\n", encoding="utf-8")
            (stage_path / "backup_manifest").write_text(
                json.dumps({"PostgreSQL-Backup-Manifest-Version": 2, "System-Identifier": 7440000000000000001, "fb": 1})
                + "\n",
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pg_verifybackup" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="backup successfully verified\n", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    res_fb = pg_lib.run_backup(
        base_dir=base_dir,
        pg_container="dalton-langalpha-postgres-1",
        mode="auto",
        tag="scheduled",
        min_free_gb=1,
        now=dt.datetime(2026, 12, 1, 9, 30, 0, tzinfo=dt.timezone.utc),
        run_fn=create_autospec(subprocess.run, side_effect=_fake_run_missing_wal_summary),
        disk_usage_fn=mock_usage,
    )
    assert res_fb["kind"] == "full"
    assert res_fb["decision_reason"] == "missing_wal_summary_fallback_full"
    assert len(basebackup_calls) == 2

    # 4. Connecting to a DIFFERENT cluster (different system_identifier) for incremental MUST fail!
    def _fake_run_wrong_cluster(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["docker", "inspect", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="dalton-postgres:18-pgvector\n", stderr="")
        if cmd[:2] == ["docker", "exec"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="on|180006|104857600|9999999999999999999|false\n", stderr=""
            )
        raise AssertionError(f"Should fail before calling {cmd}")

    with pytest.raises(pg_lib.BackupChainError, match="system_identifier"):
        pg_lib.run_backup(
            base_dir=base_dir,
            pg_container="dalton-langalpha-postgres-1",
            mode="auto",
            tag="scheduled",
            min_free_gb=1,
            now=dt.datetime(2026, 12, 2, 9, 30, 0, tzinfo=dt.timezone.utc),
            run_fn=create_autospec(subprocess.run, side_effect=_fake_run_wrong_cluster),
            disk_usage_fn=mock_usage,
        )


# ---------------------------------------------------------------------------
# 5. Shell Entrypoint Execution Tests (--help, strict project matching, end-to-end stubbed runs)
# ---------------------------------------------------------------------------


def _write_docker_stub(bin_dir: Path, base_dir: Path, restore_root: Path, log_file: Path) -> Path:
    stub = bin_dir / "docker"
    expected_uid_gid = f"{os.getuid()}:{os.getgid()}"
    stub.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
BASE_DIR="{base_dir}"
RESTORE_ROOT="{restore_root}"
LOG_FILE="{log_file}"
EXPECTED_UID_GID="{expected_uid_gid}"
cmd="${{1:-}}"
shift || true
case "$cmd" in
  ps)
    if [[ "$*" == *"com.docker.compose.project=missing-proj"* ]]; then
      exit 0
    fi
    if [[ "$*" == *"com.docker.compose.project=core-drill"* ]]; then
      echo "core-drill-pg-1"
      exit 0
    fi
    if [[ "$*" == *"status=running"* && "$*" == *"{{.Image}}"* ]]; then
      echo "dalton-langalpha-postgres-1|dalton-postgres:18-pgvector|postgres"
      echo "core-drill-pg-1|dalton-postgres:18-pgvector|postgres"
      exit 0
    fi
    if [[ "$*" == *"--format"* && "$*" == *"{{.Names}}"* ]]; then
      if [[ "$*" == *"-a"* ]]; then
        echo "dalton-langalpha-postgres-1"
        echo "core-drill-pg-1"
        echo "stub-pg-1"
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
    if [[ "$*" == *"{{.Id}}|"* ]]; then
      echo "stub-live-cid|"
      exit 0
    fi
    if [[ "$*" == *"Mounts"* ]]; then
      echo "volume|langalpha-postgresql-data|/var/lib/docker/volumes/langalpha-postgresql-data/_data"
      exit 0
    fi
    ;;
  volume)
    sub="${{1:-}}"
    if [[ "$sub" == "ls" ]]; then
      echo "langalpha-postgresql-data"
      exit 0
    fi
    if [[ "$sub" == "inspect" ]]; then
      echo "/var/lib/docker/volumes/langalpha-postgresql-data/_data"
      exit 0
    fi
    ;;
  exec)
    sql="${{@: -1}}"
    echo "EXEC: $*" >> "${{LOG_FILE}}"
    if [[ "$sql" == *"pg_control_system"* ]]; then
      echo "on|180006|10485760|7440000000000000001|false"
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
    if [[ "$*" == *"test -f "* && "$*" == *"/probe/"* ]]; then
      exit 0
    fi
    if [[ "$*" == *"pg_basebackup"* ]]; then
      has_fp=0
      has_x_stream=0
      has_user=0
      incr_arg=""
      dest_rel=""
      prev=""
      for tok in "$@"; do
        if [[ "$tok" == "-Fp" ]]; then has_fp=1; fi
        if [[ "$prev" == "-X" && "$tok" == "stream" ]]; then has_x_stream=1; fi
        if [[ "$prev" == "--user" && "$tok" == "${{EXPECTED_UID_GID}}" ]]; then has_user=1; fi
        if [[ "$tok" == --incremental=* ]]; then incr_arg="${{tok#--incremental=}}"; fi
        if [[ "$prev" == "-D" ]]; then dest_rel="${{tok#/backups/}}"; fi
        prev="$tok"
      done
      if [[ "$has_fp" -ne 1 ]]; then
        echo "STUB ERROR: pg_basebackup missing -Fp" >&2
        exit 1
      fi
      if [[ "$has_x_stream" -ne 1 ]]; then
        echo "STUB ERROR: pg_basebackup missing -X stream" >&2
        exit 1
      fi
      if [[ "$has_user" -ne 1 ]]; then
        echo "STUB ERROR: pg_basebackup missing --user ${{EXPECTED_UID_GID}}" >&2
        exit 1
      fi
      if [[ "${{STUB_REQUIRE_INCREMENTAL:-0}}" == "1" && -z "$incr_arg" ]]; then
        echo "STUB ERROR: expected --incremental=<parent_manifest>" >&2
        exit 1
      fi
      if [[ -n "$incr_arg" ]]; then
        if [[ "$incr_arg" != /backups/*/backup_manifest ]]; then
          echo "STUB ERROR: invalid --incremental path: $incr_arg" >&2
          exit 1
        fi
        rel_parent="${{incr_arg#/backups/}}"
        if [[ ! -s "${{BASE_DIR}}/${{rel_parent}}" ]]; then
          echo "STUB ERROR: parent manifest does not exist: ${{BASE_DIR}}/${{rel_parent}}" >&2
          exit 1
        fi
      fi
      echo "BASEBACKUP: dest=${{dest_rel}} incr=${{incr_arg}} args=$*" >> "${{LOG_FILE}}"
      mkdir -p "${{BASE_DIR}}/${{dest_rel}}"
      printf '18\\n' > "${{BASE_DIR}}/${{dest_rel}}/PG_VERSION"
      printf '{{"PostgreSQL-Backup-Manifest-Version":2,"System-Identifier":7440000000000000001,"dest":"%s"}}\\n' "${{dest_rel}}" > "${{BASE_DIR}}/${{dest_rel}}/backup_manifest"
      exit 0
    fi
    if [[ "$*" == *"pg_verifybackup"* ]]; then
      echo "VERIFYBACKUP: $*" >> "${{LOG_FILE}}"
      if [[ "${{STUB_FAIL_VERIFY:-0}}" == "1" ]]; then
        echo "pg_verifybackup: error: checksum mismatch injected by test" >&2
        exit 1
      fi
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
    if [[ "$*" != *"-v"* ]]; then
      echo "STUB ERROR: docker rm must pass -v to remove anonymous volumes: $*" >&2
      exit 1
    fi
    echo "RM: $*" >> "${{LOG_FILE}}"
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

    # 2. Narrowed CLI surface: prod backup rejects --skip-mount-check / --tool-mode / --pg-bin-dir;
    #    both restore entrypoints reject --output-dir / --restore-root / --volume-name / --tool-mode / ~ paths.
    for bad_flag in (["--skip-mount-check"], ["--tool-mode", "host"], ["--pg-bin-dir", "/tmp"]):
        r_bad_pb = subprocess.run(["bash", str(PROD_BACKUP_SH), *bad_flag], capture_output=True, text=True, check=False)
        assert r_bad_pb.returncode == 2, f"prod backup should reject {bad_flag}"
    for script in (STANDALONE_RESTORE_SH, PROD_RESTORE_SH):
        for bad_flag in (
            ["--output-dir", "/tmp/x"],
            ["--restore-root", "/tmp/r"],
            ["--volume-name", "myvol"],
            ["--tool-mode", "host"],
        ):
            r_bad_r = subprocess.run(["bash", str(script), *bad_flag], capture_output=True, text=True, check=False)
            assert r_bad_r.returncode == 2, f"{script.name} should reject {bad_flag}"
    r_tilde_res = subprocess.run(
        ["bash", str(STANDALONE_RESTORE_SH), "--backup-dir", "~/pg-base"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_tilde_res.returncode != 0

    # 3. End-to-end stubbed execution of standalone & prod backup + restore entrypoints
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    work_dir = tmp_path / "core-work"
    work_dir.mkdir()
    # Write a real Core .env so read-env-pg and compose-project auto-discovery are exercised end-to-end
    (work_dir / ".env").write_text(
        "COMPOSE_PROJECT_NAME=core-drill\nDB_USER=coreuser\nDB_NAME=coredb\nDB_PASSWORD=corepass\n",
        encoding="utf-8",
    )
    base_dir = work_dir / "backups" / "pg-base"
    restore_root = work_dir / "backups" / "pg-restore"
    stub_log = tmp_path / "docker_stub.log"
    _write_docker_stub(bin_dir, base_dir, restore_root, stub_log)

    detail_log = tmp_path / "pg-basebackup-detail.log"

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["DALTON_BACKUP_LOAD_ENV"] = "0"
    env["DALTON_REPO_PYTHON"] = sys.executable
    env["DALTON_EXTERNAL_MOUNT_ROOT"] = str(_find_mount_root(tmp_path))
    env["DALTON_BACKUP_ROOT"] = str(work_dir / "backups")
    env["DALTON_PG_BASE_BACKUP_DIR"] = str(base_dir)
    env["DALTON_PG_BASE_RESTORE_DIR"] = str(restore_root)
    env["DALTON_PG_BASE_MIN_FREE_GB"] = "0"
    env["DALTON_PG_BASEBACKUP_DETAIL_LOG"] = str(detail_log)

    # Missing compose project MUST fail on BOTH backup and restore entrypoints
    r_miss_bak = subprocess.run(
        ["bash", str(STANDALONE_BACKUP_SH), "--work-dir", str(work_dir), "--project-name", "missing-proj"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_miss_bak.returncode == 1
    assert "missing-proj" in r_miss_bak.stderr

    r_miss_res = subprocess.run(
        ["bash", str(STANDALONE_RESTORE_SH), "--work-dir", str(work_dir), "--project-name", "missing-proj"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_miss_res.returncode == 1
    assert "missing-proj" in r_miss_res.stderr

    # Standalone backup auto-discovers core-drill-pg-1 from .env and uses DB_USER=coreuser
    r_sb = subprocess.run(
        ["bash", str(STANDALONE_BACKUP_SH), "--work-dir", str(work_dir), "--full", "--tag", "init"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_sb.returncode == 0, f"standalone backup failed: {r_sb.stdout}\n{r_sb.stderr}"
    assert " ok  " in r_sb.stdout and "kind=full" in r_sb.stdout and "verified=true" in r_sb.stdout
    log_text = stub_log.read_text(encoding="utf-8")
    assert "core-drill-pg-1" in log_text and "-U coreuser" in log_text
    full_recs = pg_lib.load_backup_records(base_dir)
    assert len(full_recs) == 1
    full_id = full_recs[0].backup_id

    # Injected pg_verifybackup failure MUST fail and NOT publish any backup dir or metadata
    fail_verify_env = {**env, "STUB_FAIL_VERIFY": "1", "STUB_REQUIRE_INCREMENTAL": "1"}
    r_vfail = subprocess.run(
        ["bash", str(PROD_BACKUP_SH), "--pg-container", "stub-pg-1", "--incremental", "--tag", "vfail"],
        env=fail_verify_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_vfail.returncode != 0
    assert [r.backup_id for r in pg_lib.load_backup_records(base_dir)] == [full_id]
    assert detail_log.is_file()
    assert "checksum mismatch injected by test" in detail_log.read_text(encoding="utf-8")

    # Prod backup (with real verify-mount + strict stub checking -X stream and exact parent manifest)
    incr_env = {**env, "STUB_REQUIRE_INCREMENTAL": "1"}
    r_pb = subprocess.run(
        ["bash", str(PROD_BACKUP_SH), "--pg-container", "stub-pg-1", "--incremental", "--tag", "deploy"],
        env=incr_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_pb.returncode == 0, f"prod backup failed: {r_pb.stdout}\n{r_pb.stderr}"
    assert " ok  " in r_pb.stdout and "kind=incremental" in r_pb.stdout and "tag=deploy" in r_pb.stdout
    assert f"incr=/backups/{full_id}/backup_manifest" in stub_log.read_text(encoding="utf-8")

    # Standalone restore auto-discovers core-drill-pg-1 from .env, runs with --cleanup, and calls docker rm -f -v
    r_sr = subprocess.run(
        ["bash", str(STANDALONE_RESTORE_SH), "--work-dir", str(work_dir), "--cleanup"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_sr.returncode == 0, f"standalone restore failed: {r_sr.stdout}\n{r_sr.stderr}"
    assert "Restore OK:" in r_sr.stdout
    assert "仅包含 PostgreSQL 数据库" in r_sr.stdout
    assert "drill_items" in r_sr.stdout
    assert "combined_dir: removed" in r_sr.stdout
    assert "RM: -f -v stub-cid-001" in stub_log.read_text(encoding="utf-8")

    # Prod restore -> exits 0 and prints table counts + DB-only positioning note
    r_pr = subprocess.run(
        ["bash", str(PROD_RESTORE_SH), "--cleanup"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_pr.returncode == 0, f"prod restore failed: {r_pr.stdout}\n{r_pr.stderr}"
    assert "Restore OK:" in r_pr.stdout
    assert "仅包含 PostgreSQL 数据库" in r_pr.stdout
    assert "drill_items" in r_pr.stdout


def test_prod_verify_mount_rejects_off_mount_backup_root_and_cross_device_staging(tmp_path: Path) -> None:
    backup_lib_path = REPO_ROOT / "scripts" / "dalton" / "ops" / "backup_lib.py"
    backup_lib = _load_module("backup_lib_mount_test", backup_lib_path)

    # 1. verify-mount CLI parses multiple paths in one --target-path AND repeated --target-path flags
    parser = backup_lib.build_arg_parser()
    parsed_multi = parser.parse_args(["verify-mount", "--mount-root", "/m", "--target-path", "/a", "/b", "/c"])
    assert parsed_multi.target_path == ["/a", "/b", "/c"]
    parsed_rep = parser.parse_args(
        ["verify-mount", "--mount-root", "/m", "--target-path", "/a", "--target-path", "/b", "--target-path", "/c"]
    )
    assert parsed_rep.target_path == ["/a", "/b", "/c"]

    # 2. Fake mount root inside tmp_path: backup_root OUTSIDE fake mount while restore_root IS inside -> rejected!
    ext_mount = tmp_path / "fake-ext-ssd"
    ext_mount.mkdir()
    good_restore = ext_mount / "Dalton" / "backups" / "pg-restore"
    good_restore.mkdir(parents=True)
    off_mount_backup = tmp_path / "internal-disk" / "pg-base"
    off_mount_backup.mkdir(parents=True)

    _FakeStat = namedtuple("_FakeStat", ["st_dev"])
    is_mount_mock = create_autospec(os.path.ismount, side_effect=lambda p: Path(p).resolve() == ext_mount.resolve())
    stat_same_mock = create_autospec(os.stat, return_value=_FakeStat(st_dev=777))

    # Backup root outside mount root -> MUST fail
    with pytest.raises(backup_lib.MountCheckError, match="outside external mount"):
        backup_lib.verify_external_mount(
            ext_mount, off_mount_backup, is_mount_fn=is_mount_mock, stat_fn=stat_same_mock
        )

    # 3. Backup root and restore root on ext_mount, but .staging on a DIFFERENT device (st_dev=888 != 777) -> MUST fail!
    good_backup = ext_mount / "Dalton" / "backups" / "pg-base"
    bad_staging = good_backup / ".staging"
    bad_staging.mkdir(parents=True)

    def _cross_dev_stat(p: Path) -> Any:
        return _FakeStat(st_dev=888 if Path(p).resolve() == bad_staging.resolve() else 777)

    stat_cross_mock = create_autospec(os.stat, side_effect=_cross_dev_stat)
    backup_lib.verify_external_mount(ext_mount, good_backup, is_mount_fn=is_mount_mock, stat_fn=stat_cross_mock)
    backup_lib.verify_external_mount(ext_mount, good_restore, is_mount_fn=is_mount_mock, stat_fn=stat_cross_mock)
    with pytest.raises(backup_lib.MountCheckError, match="different device"):
        backup_lib.verify_external_mount(ext_mount, bad_staging, is_mount_fn=is_mount_mock, stat_fn=stat_cross_mock)

    # 4. Real shell execution of prod backup & restore when backup_dir is off-mount (or .staging symlinks off-mount)
    #    using a real non-root mount point if /Volumes/EveSSD or /dev is distinct, plus CLI verify-mount check
    mount_root = _find_mount_root(tmp_path)
    # Using /dev as a distinct filesystem mount on macOS/Linux (always mounted, different st_dev from tmp_path)
    if os.path.ismount("/dev") and os.stat("/dev").st_dev != os.stat(tmp_path).st_dev:
        # Case A: backup_dir is on tmp_path (NOT /dev), restore_root is inside /dev -> MUST fail on backup_dir!
        env_off = {
            **dict(os.environ),
            "DALTON_BACKUP_LOAD_ENV": "0",
            "DALTON_REPO_PYTHON": sys.executable,
            "DALTON_EXTERNAL_MOUNT_ROOT": "/dev",
            "DALTON_PG_BASE_BACKUP_DIR": str(tmp_path / "off-dev-pg-base"),
            "DALTON_PG_BASE_RESTORE_DIR": "/dev/null-restore",
            "DALTON_PG_BASEBACKUP_DETAIL_LOG": str(tmp_path / "off-dev-detail.log"),
        }
        r_bak_off = subprocess.run(
            ["bash", str(PROD_BACKUP_SH)], env=env_off, capture_output=True, text=True, check=False
        )
        assert r_bak_off.returncode == 1
        assert "mount_check" in r_bak_off.stdout and "outside external mount" in r_bak_off.stdout

        r_res_off = subprocess.run(
            ["bash", str(PROD_RESTORE_SH)], env=env_off, capture_output=True, text=True, check=False
        )
        assert r_res_off.returncode == 1
        assert "outside external mount" in r_res_off.stderr

        # Case B: backup_dir & restore_root are on mount_root, but .staging symlinks onto /dev (cross-device!)
        cross_base = tmp_path / "cross-staging-base"
        cross_base.mkdir()
        (cross_base / ".staging").symlink_to("/dev")
        cross_restore = tmp_path / "cross-staging-restore"
        cross_restore.mkdir()
        env_cross = {
            **dict(os.environ),
            "DALTON_BACKUP_LOAD_ENV": "0",
            "DALTON_REPO_PYTHON": sys.executable,
            "DALTON_EXTERNAL_MOUNT_ROOT": str(mount_root),
            "DALTON_PG_BASE_BACKUP_DIR": str(cross_base),
            "DALTON_PG_BASE_RESTORE_DIR": str(cross_restore),
            "DALTON_PG_BASEBACKUP_DETAIL_LOG": str(tmp_path / "cross-staging-detail.log"),
        }
        r_bak_cross = subprocess.run(
            ["bash", str(PROD_BACKUP_SH)], env=env_cross, capture_output=True, text=True, check=False
        )
        assert r_bak_cross.returncode == 1
        assert "different device" in r_bak_cross.stdout or "outside external mount" in r_bak_cross.stdout

        r_res_cross = subprocess.run(
            ["bash", str(PROD_RESTORE_SH)], env=env_cross, capture_output=True, text=True, check=False
        )
        assert r_res_cross.returncode == 1
        assert "different device" in r_res_cross.stderr or "outside external mount" in r_res_cross.stderr


# ---------------------------------------------------------------------------
# 6. Ops Status: Strict 36h Incremental Rule, Weekly Full Exemption, Shared Path, Corrupt Record Isolation
# ---------------------------------------------------------------------------


def _sample_sender_sig(code: str, detail: str) -> tuple[bool, int | None, str | None]:
    return True, 200, None


def test_ops_status_pg_basebackup_strict_36h_incr_rule_shared_path_and_bad_record_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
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

    # Plist points DALTON_PG_BASE_BACKUP_DIR to custom_base_dir -> plist MUST take precedence over exporter env!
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
    resolved_dir = ops_mod.resolve_pg_basebackup_dir(
        plist_file=plist_file,
        env={"DALTON_PG_BASE_BACKUP_DIR": str(tmp_path / "exporter-env-wrong-dir")},
    )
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

    # Case B: Weekly full day exemption covers up to 26h (covering Tuesday 04:30 scheduled incr completion)
    mon_full_ts = dt.datetime(2026, 11, 30, 4, 30, 0, tzinfo=utc)
    tue_0530 = mon_full_ts + dt.timedelta(hours=25)  # 25h after weekly full, 49h after Sunday incr
    mon_full = {"backup_id": "full-mon", "kind": "full", "completed_at": mon_full_ts.isoformat(), "verified": True}
    sun_incr = {
        "backup_id": "incr-sun",
        "kind": "incremental",
        "completed_at": (mon_full_ts - dt.timedelta(hours=24)).isoformat(),
        "verified": True,
    }
    assert (
        ops_mod.evaluate_pg_basebackup_staleness(
            latest_full=mon_full,
            latest_incremental=sun_incr,
            verified_fulls_this_week=1,
            now=tue_0530,
            tz=utc,
        )
        == []
    )

    # Case B2: Lock actively held by a running backup suppresses incremental_overdue!
    tue_0730 = mon_full_ts + dt.timedelta(hours=27)  # past 26h exemption
    assert (
        ops_mod.evaluate_pg_basebackup_staleness(
            latest_full=mon_full,
            latest_incremental=sun_incr,
            verified_fulls_this_week=1,
            backup_in_progress=True,
            now=tue_0730,
            tz=utc,
        )
        == []
    )
    # Real flock detection on .pg-basebackup.lock
    lock_file = custom_base_dir / pg_lib.LOCK_FILENAME
    with lock_file.open("a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            # Verify via a separate file descriptor (or same process check: on macOS/BSD flock is per-open-file-description!)
            assert ops_mod._is_pg_basebackup_lock_held(custom_base_dir) is True
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
    assert ops_mod._is_pg_basebackup_lock_held(custom_base_dir) is False

    # Case C: Repeated full backups in same ISO week (verified_fulls_this_week == 2) MUST NOT suppress incremental alert!
    rep_issues = ops_mod.evaluate_pg_basebackup_staleness(
        latest_full=mon_full,
        latest_incremental=sun_incr,
        verified_fulls_this_week=2,
        now=tue_0530,
        tz=utc,
    )
    assert [i["reason"] for i in rep_issues] == ["incremental_overdue"]

    # Case D: >26h after weekly full with no active lock and no new incremental -> exemption expired -> alerts!
    expired_exempt = ops_mod.evaluate_pg_basebackup_staleness(
        latest_full=mon_full,
        latest_incremental=sun_incr,
        verified_fulls_this_week=1,
        now=tue_0730,
        tz=utc,
    )
    assert [i["reason"] for i in expired_exempt] == ["incremental_overdue"]

    # Case D2: status.json slot kind mismatch (putting a "full" record into latest_incremental) is rejected
    # and NEVER resets the 36h incremental timer!
    slot_dir = tmp_path / "slot-mismatch-base"
    slot_dir.mkdir()
    pg_lib.atomic_write_json(
        slot_dir / pg_lib.STATUS_FILENAME,
        {
            "last_run_at": now.isoformat(),
            "last_run_ok": True,
            "latest_full": mon_full,
            "latest_incremental": {
                "backup_id": "full-disguised",
                "kind": "full",
                "completed_at": (now - dt.timedelta(hours=1)).isoformat(),
                "size_bytes": 100,
                "verified": True,
            },
        },
    )
    slot_state = ops_mod._load_pg_basebackup_state(slot_dir, now=now, tz=utc)
    assert slot_state["latest_incremental"] is None
    assert any("latest_incremental:kind_mismatch:full" in c for c in slot_state["corrupt_records"])

    # Case E: Corrupt meta records (non-numeric AND 1e400 OverflowError size_bytes) must NOT crash exporter
    # or discard healthy sibling records; other jobs still export!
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
    (custom_base_dir / "meta" / "corrupt-overflow.json").write_text(
        '{"backup_id": "incr-inf", "kind": "incremental", "size_bytes": 1e400, '
        f'"completed_at": "{now.isoformat()}", "verified": true}}\n',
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
    assert by_key["ops-pg-basebackup"]["latest_full"]["backup_id"] == "full-1"
    assert by_key["ops-pg-basebackup"]["latest_incremental"]["backup_id"] == "incr-1"
    assert by_key["ops-pg-basebackup"]["stale_reasons"] == []
    assert any("corrupt-bad.json" in c for c in by_key["ops-pg-basebackup"]["corrupt_records"])
    assert any("corrupt-overflow.json" in c for c in by_key["ops-pg-basebackup"]["corrupt_records"])

    # Case F: 8-day full backup boundary (7d23h59m OK vs 8d0h01m triggers full_overdue via backup_failed)
    full_just_under_8d = {
        "backup_id": "full-7d23h59m",
        "kind": "full",
        "completed_at": (now - dt.timedelta(days=8) + dt.timedelta(minutes=1)).isoformat(),
        "verified": True,
    }
    fresh_incr = {
        "backup_id": "incr-fresh",
        "kind": "incremental",
        "completed_at": (now - dt.timedelta(hours=4)).isoformat(),
        "verified": True,
    }
    assert (
        ops_mod.evaluate_pg_basebackup_staleness(
            latest_full=full_just_under_8d,
            latest_incremental=fresh_incr,
            verified_fulls_this_week=0,
            now=now,
            tz=utc,
        )
        == []
    )
    full_just_over_8d = {
        "backup_id": "full-8d0h01m",
        "kind": "full",
        "completed_at": (now - dt.timedelta(days=8) - dt.timedelta(minutes=1)).isoformat(),
        "verified": True,
    }
    over_8d_issues = ops_mod.evaluate_pg_basebackup_staleness(
        latest_full=full_just_over_8d,
        latest_incremental=fresh_incr,
        verified_fulls_this_week=0,
        now=now,
        tz=utc,
    )
    assert [i["reason"] for i in over_8d_issues] == ["full_overdue"]

    # Case G: Cooldown dedup when overdue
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

    # Case H: CLI main() resolves backup dir AFTER arg parsing from --pg-basebackup-plist,
    #         pinned clock, isolated alert transport via create_autospec, and cleared host gateway env!
    cli_dir = tmp_path / "plist-arg-pg-base"
    cli_dir.mkdir()
    _make_record(cli_dir, backup_id="full-cli", kind="full", completed_at=now - dt.timedelta(hours=10))
    _make_record(
        cli_dir,
        backup_id="incr-cli",
        kind="incremental",
        completed_at=now - dt.timedelta(hours=2),
        chain_full_id="full-cli",
        parent_id="full-cli",
    )
    cli_plist = tmp_path / "custom-cli.plist"
    cli_plist.write_bytes(
        plistlib.dumps(
            {
                "Label": "com.dalton.pg-basebackup",
                "ProgramArguments": ["/bin/bash", "pg_incremental_backup.sh", "--backup-dir", str(cli_dir)],
                "StartCalendarInterval": {"Hour": 4, "Minute": 30},
            }
        )
    )
    assert ops_mod.resolve_pg_basebackup_dir(plist_file=cli_plist, env={"DALTON_PG_BASE_BACKUP_DIR": "/wrong"}) == cli_dir
    cli_out = tmp_path / "cli_ops_status.json"
    for env_key in (
        "DALTON_PG_BASE_BACKUP_DIR",
        "DALTON_BACKUP_ROOT",
        "DALTON_EXTERNAL_MOUNT_ROOT",
        "DALTON_CHANNEL_GATEWAY_URL",
        "DALTON_GATEWAY_SERVICE_TOKEN",
        "DALTON_SERVICE_TOKEN",
    ):
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setenv("LAUNCHCTL_BIN", str(stub_launchctl))
    monkeypatch.setattr(
        ops_mod,
        "sample_short_observation_metrics",
        create_autospec(ops_mod.sample_short_observation_metrics),
    )
    isolated_sender = create_autospec(_sample_sender_sig, return_value=(True, 200, None))
    orig_export_once = ops_mod.export_once

    def _pinned_export_once(*args: Any, **kwargs: Any) -> dict[str, Any]:
        kwargs["now"] = now
        kwargs["alert_sender"] = isolated_sender
        return orig_export_once(*args, **kwargs)

    monkeypatch.setattr(ops_mod, "export_once", create_autospec(ops_mod.export_once, side_effect=_pinned_export_once))
    rc = ops_mod.main(
        [
            "--output",
            str(cli_out),
            "--pg-backup-log",
            str(pg_log),
            "--pg-backup-plist",
            str(pg_plist),
            "--pg-basebackup-plist",
            str(cli_plist),
            "--pg-basebackup-alert-state",
            str(tmp_path / "cli_alert_state.json"),
            "--watchdog-plist",
            str(wd_plist),
            "--watchdog-failures",
            str(wd_failures),
            "--redis-diag-dir",
            str(tmp_path / "no-redis"),
            "--gateway-url",
            "",
            "--gateway-env-file",
            str(tmp_path / "nonexistent-gateway.env"),
            "--short-obs-output",
            str(tmp_path / "short_obs.json"),
            "--public-stdio-metrics",
            str(tmp_path / "stdio.json"),
        ]
    )
    assert rc == 0
    assert isolated_sender.call_count == 0
    cli_payload = json.loads(cli_out.read_text(encoding="utf-8"))
    cli_job = next(j for j in cli_payload["jobs"] if j["key"] == "ops-pg-basebackup")
    assert cli_job["latest_full"]["backup_id"] == "full-cli"
    assert cli_job["latest_incremental"]["backup_id"] == "incr-cli"
    assert cli_job["stale_reasons"] == []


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
    assert parsed["EnvironmentVariables"]["DALTON_PG_BASE_RETAIN_FULLS"] == "2"
    assert "DALTON_PG_BASE_MIN_FREE_GB" not in parsed["EnvironmentVariables"]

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
    assert sched == {"Hour": 12, "Minute": 45}
    assert old_sched == {"Weekday": 0, "Hour": 13, "Minute": 0}

    data_backup_plist = plistlib.loads(
        (REPO_ROOT / "scripts/dalton/ops/launchd/com.dalton.data-backup.plist.template").read_bytes()
    )
    assert data_backup_plist["StartCalendarInterval"] == {"Weekday": 0, "Hour": 14, "Minute": 0}

    db_offsite_plist = plistlib.loads(
        (REPO_ROOT / "scripts/dalton/ops/launchd/com.dalton.db-offsite.plist.template").read_bytes()
    )
    assert db_offsite_plist["StartCalendarInterval"] == {"Weekday": 0, "Hour": 14, "Minute": 30}


def test_prod_backup_test_guard_rejects_production_library_logs_path(tmp_path: Path) -> None:
    """During pytest runs, pg_incremental_backup.sh must fail immediately if DETAIL_LOG resolves under ~/Library/Logs/."""
    base_env = {
        **dict(os.environ),
        "DALTON_BACKUP_LOAD_ENV": "0",
        "DALTON_REPO_PYTHON": sys.executable,
        "DALTON_EXTERNAL_MOUNT_ROOT": str(_find_mount_root(tmp_path)),
        "DALTON_PG_BASE_BACKUP_DIR": str(tmp_path / "pg-base"),
        "DALTON_PG_BASE_RESTORE_DIR": str(tmp_path / "pg-restore"),
    }
    base_env.pop("DALTON_PG_BASEBACKUP_DETAIL_LOG", None)
    assert base_env.get("PYTEST_CURRENT_TEST"), "pytest must set PYTEST_CURRENT_TEST for this guard"

    # 1. Default unset env -> resolves to ~/Library/Logs/dalton-pg-basebackup-detail.log -> rejected
    r_default = subprocess.run(
        ["bash", str(PROD_BACKUP_SH)],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_default.returncode == 1
    assert "test_log_guard" in r_default.stderr

    # 2. Explicit tilde path under ~/Library/Logs -> rejected
    r_tilde = subprocess.run(
        ["bash", str(PROD_BACKUP_SH)],
        env={**base_env, "DALTON_PG_BASEBACKUP_DETAIL_LOG": "~/Library/Logs/custom-test.log"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_tilde.returncode == 1
    assert "test_log_guard" in r_tilde.stderr

    # 3. Traversal path resolving under ~/Library/Logs -> rejected
    home_logs_trav = f"{os.path.expanduser('~')}/Library/Logs/sub/../escaped.log"
    r_trav = subprocess.run(
        ["bash", str(PROD_BACKUP_SH)],
        env={**base_env, "DALTON_PG_BASEBACKUP_DETAIL_LOG": home_logs_trav},
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_trav.returncode == 1
    assert "test_log_guard" in r_trav.stderr

    # 4. Runbook documents DALTON_PG_BASEBACKUP_DETAIL_LOG override
    runbook_text = (REPO_ROOT / "scripts/dalton/ops/prod/PG_INCREMENTAL_BACKUP_RUNBOOK.md").read_text(encoding="utf-8")
    assert "DALTON_PG_BASEBACKUP_DETAIL_LOG" in runbook_text
