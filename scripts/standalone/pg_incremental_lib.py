#!/usr/bin/env python3
"""Shared PostgreSQL 18 incremental physical backup & restore library.

Stdlib-only Python 3 so both Standalone Core (Linux/Docker) and Everflow
production (macOS host launchd) share one implementation with zero third-party
dependencies.

Directory layout under ``base_dir`` (e.g. ``<work-dir>/backups/pg-base`` or
``/Volumes/EveSSD/Dalton/backups/pg-base``):
- ``full-<YYYYMMDD-HHMMSSZ>[-<tag>]/``: verified plain-format full base backup
- ``incr-<YYYYMMDD-HHMMSSZ>[-<tag>]/``: verified plain-format incremental backup
- ``meta/<backup_id>.json``: atomic per-backup metadata (kept outside the backup
  directory so ``pg_verifybackup`` sees a clean PostgreSQL backup tree)
- ``status.json``: atomic latest summary consumed by ops status exporters
- ``.staging/``: same-volume staging area for atomic promotion
- ``.pg-basebackup.lock``: exclusive ``fcntl.flock`` serializing backup/prune
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import dataclasses
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Iterator, Mapping, Sequence

SCHEMA_VERSION = 1
DEFAULT_RETAIN_FULL_WEEKS = 4
DEFAULT_FULL_FREE_MULTIPLIER = 1.25
DEFAULT_INCR_FREE_MULTIPLIER = 0.50
DEFAULT_MIN_FREE_BYTES_FLOOR = 256 * 1024 * 1024  # 256 MiB safety floor
DEFAULT_READY_TIMEOUT_S = 180
DEFAULT_PG_PORT = 5432
MIN_PG_MAJOR_VERSION = 18

LOCK_FILENAME = ".pg-basebackup.lock"
META_DIRNAME = "meta"
STAGING_DIRNAME = ".staging"
STATUS_FILENAME = "status.json"

# Protected production names & paths that restore MUST refuse to touch.
DEFAULT_FORBIDDEN_CONTAINER_NAMES: frozenset[str] = frozenset(
    {
        "dalton-langalpha-postgres-1",
        "langalpha-postgres-1",
        "postgres",
    }
)
DEFAULT_FORBIDDEN_VOLUME_NAMES: frozenset[str] = frozenset(
    {
        "langalpha-postgresql-data",
        "dalton-langalpha_langalpha-postgresql-data",
        "dalton_langalpha-postgresql-data",
    }
)
DEFAULT_FORBIDDEN_VOLUME_SUFFIXES: tuple[str, ...] = (
    "langalpha-postgresql-data",
    "_postgresql-data",
    "-postgresql-data",
)
DEFAULT_FORBIDDEN_PATHS: frozenset[str] = frozenset(
    {
        "/",
        "/var/lib/postgresql",
        "/var/lib/postgresql/data",
    }
)

_SAFE_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_PG_VERSION_NUM_RE = re.compile(r"(\d+)(?:\.\d+)?")

DEFAULT_HOST_PG_BIN_CANDIDATES: tuple[str, ...] = (
    "/opt/homebrew/opt/postgresql@18/bin",
    "/usr/local/opt/postgresql@18/bin",
    "/usr/lib/postgresql/18/bin",
    "/usr/pgsql-18/bin",
)


class BackupError(RuntimeError):
    """Base error for PostgreSQL incremental physical backup/restore."""


class InsufficientSpaceError(BackupError):
    """Raised when the backup destination filesystem lacks required free space."""


class RestoreSafetyError(BackupError):
    """Raised when a restore target threatens production data or containers."""


class BackupChainError(BackupError):
    """Raised when an incremental backup chain is missing or inconsistent."""


@dataclasses.dataclass(frozen=True)
class BackupRecord:
    """Persisted metadata for one physical base backup (full or incremental)."""

    backup_id: str
    kind: str  # "full" | "incremental"
    tag: str
    chain_full_id: str
    parent_id: str | None
    created_at: str
    completed_at: str
    size_bytes: int
    human_size: str
    verified: bool
    verified_at: str | None
    backup_path: str
    manifest_path: str
    pg_version: str = "18"
    tool_mode: str = "docker"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "backup_id": self.backup_id,
            "kind": self.kind,
            "tag": self.tag,
            "chain_full_id": self.chain_full_id,
            "parent_id": self.parent_id,
            "created_at": self.created_at,
            "completed_at": self.completed_at,
            "size_bytes": self.size_bytes,
            "human_size": self.human_size,
            "verified": self.verified,
            "verified_at": self.verified_at,
            "backup_path": self.backup_path,
            "manifest_path": self.manifest_path,
            "pg_version": self.pg_version,
            "tool_mode": self.tool_mode,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BackupRecord:
        backup_id = str(data.get("backup_id") or "").strip()
        kind = str(data.get("kind") or "").strip().lower()
        if not backup_id or kind not in ("full", "incremental"):
            raise ValueError(f"Invalid backup metadata record: backup_id={backup_id!r}, kind={kind!r}")
        chain_full_id = str(data.get("chain_full_id") or (backup_id if kind == "full" else "")).strip()
        if not chain_full_id:
            raise ValueError(f"Missing chain_full_id for backup {backup_id!r}")
        raw_parent = data.get("parent_id")
        parent_id = str(raw_parent).strip() if raw_parent else None
        return cls(
            backup_id=backup_id,
            kind=kind,
            tag=str(data.get("tag") or "scheduled").strip(),
            chain_full_id=chain_full_id,
            parent_id=parent_id,
            created_at=str(data.get("created_at") or "").strip(),
            completed_at=str(data.get("completed_at") or data.get("created_at") or "").strip(),
            size_bytes=max(0, int(data.get("size_bytes") or 0)),
            human_size=str(data.get("human_size") or format_human_bytes(int(data.get("size_bytes") or 0))),
            verified=bool(data.get("verified", False)),
            verified_at=str(data["verified_at"]).strip() if data.get("verified_at") else None,
            backup_path=str(data.get("backup_path") or "").strip(),
            manifest_path=str(data.get("manifest_path") or "").strip(),
            pg_version=str(data.get("pg_version") or "18").strip(),
            tool_mode=str(data.get("tool_mode") or "docker").strip(),
        )


@dataclasses.dataclass(frozen=True)
class BackupDecision:
    """Result of deciding whether the next run should be full or incremental."""

    kind: str  # "full" | "incremental"
    reason: str
    parent: BackupRecord | None = None
    chain_full_id: str | None = None


@dataclasses.dataclass(frozen=True)
class PrunePlan:
    """Directories and metadata files selected for retention pruning."""

    prune_ids: tuple[str, ...]
    keep_ids: tuple[str, ...]
    pruned_full_ids: tuple[str, ...]
    kept_full_ids: tuple[str, ...]


def parse_iso_utc(raw: Any) -> dt.datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def format_human_bytes(num_bytes: int) -> str:
    val = float(max(0, int(num_bytes)))
    for unit in ("B", "K", "M", "G", "T"):
        if val < 1024.0 or unit == "T":
            if unit == "B":
                return f"{int(val)}B"
            if val >= 100:
                return f"{val:.0f}{unit}"
            return f"{val:.1f}{unit}"
        val /= 1024.0
    return f"{int(num_bytes)}B"


def sanitize_tag(raw: str | None) -> str:
    tag = (raw or "scheduled").strip()
    if not tag:
        return "scheduled"
    if not _SAFE_TAG_RE.fullmatch(tag):
        raise ValueError(
            f"Invalid --tag {tag!r}: must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,47}}$"
        )
    return tag


def make_backup_id(kind: str, tag: str, *, now: dt.datetime | None = None) -> str:
    ts = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    prefix = "full" if kind == "full" else "incr"
    stamp = ts.strftime("%Y%m%d-%H%M%SZ")
    if tag and tag not in ("scheduled", "auto"):
        return f"{prefix}-{stamp}-{tag}"
    return f"{prefix}-{stamp}"


def dir_size_bytes(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        root_p = Path(root)
        for name in files:
            fp = root_p / name
            try:
                if not fp.is_symlink():
                    total += fp.stat().st_size
            except OSError:
                pass
    return total


def atomic_write_json(path: Path, payload: Mapping[str, Any], *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    rendered = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        tmp.write_text(rendered, encoding="utf-8")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


@contextmanager
def backup_base_lock(base_dir: Path) -> Iterator[Path]:
    """Acquire an exclusive flock for ``base_dir`` so concurrent backups serialize safely."""
    base_dir.mkdir(parents=True, exist_ok=True)
    lock_path = base_dir / LOCK_FILENAME
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield lock_path
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def load_backup_records(base_dir: Path) -> list[BackupRecord]:
    """Load all valid backup metadata records under ``base_dir/meta/``, sorted oldest-first."""
    meta_dir = base_dir / META_DIRNAME
    if not meta_dir.is_dir():
        return []
    records: list[BackupRecord] = []
    for path in sorted(meta_dir.glob("*.json")):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, Mapping):
                records.append(BackupRecord.from_dict(raw))
        except Exception:
            continue
    records.sort(key=lambda r: (r.completed_at or r.created_at, r.backup_id))
    return records


def record_backup_dir(base_dir: Path, record: BackupRecord) -> Path:
    """Resolve the on-disk directory for ``record`` (preferring ``base_dir/<backup_id>``)."""
    candidate = base_dir / record.backup_id
    if candidate.is_dir():
        return candidate
    if record.backup_path:
        return Path(record.backup_path)
    return candidate


def record_has_valid_manifest(base_dir: Path, record: BackupRecord) -> bool:
    bdir = record_backup_dir(base_dir, record)
    manifest = bdir / "backup_manifest"
    return bdir.is_dir() and manifest.is_file() and manifest.stat().st_size > 0


def _iso_week_key(ts: dt.datetime, tz: dt.tzinfo) -> tuple[int, int]:
    local_ts = ts.astimezone(tz)
    iso = local_ts.isocalendar()
    return (int(iso.year), int(iso.week))


def decide_backup_kind(
    records: Sequence[BackupRecord],
    *,
    base_dir: Path | None = None,
    mode: str = "auto",
    now: dt.datetime | None = None,
    tz: dt.tzinfo | None = None,
    manifest_exists_fn: Callable[[BackupRecord], bool] | None = None,
) -> BackupDecision:
    """Decide whether to perform a full or incremental backup and choose the parent manifest.

    Rules:
    - ``mode == "full"``: always take a full backup.
    - ``mode == "incremental"``: require a verified prior backup with a readable
      ``backup_manifest`` on disk; raise :class:`BackupChainError` if none exists.
    - ``mode == "auto"``: if a verified full backup exists in the current ISO week
      (in ``tz``, defaulting to host local timezone) AND its chain head has a valid
      ``backup_manifest`` on disk, take an incremental backup based on the latest
      verified backup in that chain; otherwise take a full backup.
    """
    eff_mode = (mode or "auto").strip().lower()
    if eff_mode not in ("auto", "full", "incremental"):
        raise ValueError(f"Unsupported backup mode: {mode!r} (expected auto|full|incremental)")

    if eff_mode == "full":
        return BackupDecision(kind="full", reason="forced_full")

    eff_tz = tz or dt.datetime.now().astimezone().tzinfo or dt.timezone.utc
    now_utc = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    cur_week = _iso_week_key(now_utc, eff_tz)

    def _has_manifest(rec: BackupRecord) -> bool:
        if manifest_exists_fn is not None:
            return bool(manifest_exists_fn(rec))
        if base_dir is not None:
            return record_has_valid_manifest(base_dir, rec)
        return bool(rec.manifest_path)

    verified_records = [
        r
        for r in records
        if r.verified and parse_iso_utc(r.completed_at or r.created_at) is not None
    ]
    verified_records.sort(
        key=lambda r: (
            parse_iso_utc(r.completed_at or r.created_at) or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
            r.backup_id,
        )
    )

    verified_fulls = [r for r in verified_records if r.kind == "full" and _has_manifest(r)]

    if eff_mode == "incremental":
        # Pick the newest verified chain whose root full exists and has a valid manifest.
        valid_full_ids = {r.backup_id for r in verified_fulls}
        candidates = [
            r
            for r in verified_records
            if r.chain_full_id in valid_full_ids and _has_manifest(r)
        ]
        if not candidates:
            raise BackupChainError(
                "No verified parent backup with backup_manifest found; run with --full first."
            )
        parent = candidates[-1]
        return BackupDecision(
            kind="incremental",
            reason="forced_incremental",
            parent=parent,
            chain_full_id=parent.chain_full_id,
        )

    # Auto mode: look for a verified full backup created in the current ISO week.
    this_week_fulls = [
        r
        for r in verified_fulls
        if _iso_week_key(parse_iso_utc(r.completed_at or r.created_at) or now_utc, eff_tz) == cur_week
    ]
    if not this_week_fulls:
        return BackupDecision(kind="full", reason="no_verified_full_this_week")

    active_full = this_week_fulls[-1]
    chain_members = [
        r
        for r in verified_records
        if r.chain_full_id == active_full.backup_id and _has_manifest(r)
    ]
    if not chain_members:
        return BackupDecision(kind="full", reason="active_chain_manifest_missing")

    parent = chain_members[-1]
    return BackupDecision(
        kind="incremental",
        reason="weekly_full_present",
        parent=parent,
        chain_full_id=active_full.backup_id,
    )


def select_backups_to_prune(
    records: Sequence[BackupRecord],
    *,
    retain_full_weeks: int = DEFAULT_RETAIN_FULL_WEEKS,
    now: dt.datetime | None = None,
) -> PrunePlan:
    """Select expired full backups and all incrementals belonging to them.

    Retention contract:
    - Full backups are retained for ``retain_full_weeks`` weeks (default 4 weeks = 28 days).
    - The single newest verified full backup is ALWAYS kept (even if older than the window)
      so pruning never leaves the archive without a valid baseline.
    - Every incremental backup is kept until its owning full backup (``chain_full_id``) is
      pruned; when a full backup is pruned, every incremental in its chain is pruned with it
      (incrementals ordered before their owning full backup).
    - Orphan incrementals whose ``chain_full_id`` is not in the kept full set are pruned.
    """
    weeks = max(1, int(retain_full_weeks))
    now_utc = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    cutoff = now_utc - dt.timedelta(days=weeks * 7)

    full_records = [r for r in records if r.kind == "full"]
    full_records.sort(
        key=lambda r: (
            parse_iso_utc(r.completed_at or r.created_at) or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
            r.backup_id,
        )
    )

    verified_fulls = [r for r in full_records if r.verified]
    newest_verified_full_id = verified_fulls[-1].backup_id if verified_fulls else None

    kept_full_ids: set[str] = set()
    pruned_full_ids: list[str] = []
    for rec in full_records:
        ts = parse_iso_utc(rec.completed_at or rec.created_at)
        if rec.backup_id == newest_verified_full_id:
            kept_full_ids.add(rec.backup_id)
        elif ts is not None and ts > cutoff:
            kept_full_ids.add(rec.backup_id)
        else:
            pruned_full_ids.append(rec.backup_id)

    pruned_full_set = set(pruned_full_ids)
    # Delete incrementals before their owning full backup so an interruption never orphans a chain.
    prune_incrs: list[str] = []
    keep_ids: list[str] = []
    for rec in records:
        if rec.kind == "full":
            if rec.backup_id in kept_full_ids:
                keep_ids.append(rec.backup_id)
        else:
            if rec.chain_full_id in kept_full_ids:
                keep_ids.append(rec.backup_id)
            else:
                prune_incrs.append(rec.backup_id)

    prune_order = tuple(prune_incrs + [fid for fid in pruned_full_ids if fid in pruned_full_set])
    return PrunePlan(
        prune_ids=prune_order,
        keep_ids=tuple(sorted(keep_ids)),
        pruned_full_ids=tuple(pruned_full_ids),
        kept_full_ids=tuple(sorted(kept_full_ids)),
    )


def prune_expired_backups(
    base_dir: Path,
    *,
    retain_full_weeks: int = DEFAULT_RETAIN_FULL_WEEKS,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Apply :func:`select_backups_to_prune` on disk under ``base_dir``."""
    records = load_backup_records(base_dir)
    plan = select_backups_to_prune(records, retain_full_weeks=retain_full_weeks, now=now)
    by_id = {r.backup_id: r for r in records}
    removed: list[str] = []

    for bid in plan.prune_ids:
        rec = by_id.get(bid)
        if rec is None:
            continue
        bdir = base_dir / rec.backup_id
        meta_file = base_dir / META_DIRNAME / f"{rec.backup_id}.json"
        if bdir.exists() and not bdir.is_symlink():
            shutil.rmtree(bdir)
        if meta_file.exists() or meta_file.is_symlink():
            meta_file.unlink(missing_ok=True)
        removed.append(bid)

    return {
        "pruned_ids": removed,
        "pruned_count": len(removed),
        "kept_count": len(plan.keep_ids),
        "kept_full_ids": list(plan.kept_full_ids),
    }


def resolve_restore_chain(
    records: Sequence[BackupRecord],
    *,
    base_dir: Path | None = None,
    target_id: str | None = None,
    manifest_exists_fn: Callable[[BackupRecord], bool] | None = None,
) -> list[BackupRecord]:
    """Resolve the ordered ``[full, incr_1, ..., target]`` chain for ``pg_combinebackup``."""
    by_id = {r.backup_id: r for r in records}
    verified = [r for r in records if r.verified]
    verified.sort(
        key=lambda r: (
            parse_iso_utc(r.completed_at or r.created_at) or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
            r.backup_id,
        )
    )

    if target_id:
        target = by_id.get(target_id.strip())
        if target is None:
            raise BackupChainError(f"Backup ID not found: {target_id!r}")
        if not target.verified:
            raise BackupChainError(f"Refusing to restore unverified backup: {target_id!r}")
    else:
        if not verified:
            raise BackupChainError("No verified backups found to restore.")
        target = verified[-1]

    chain: list[BackupRecord] = []
    seen: set[str] = set()
    cur: BackupRecord | None = target
    while cur is not None:
        if cur.backup_id in seen:
            raise BackupChainError(f"Cycle detected in backup chain at {cur.backup_id!r}")
        seen.add(cur.backup_id)
        if not cur.verified:
            raise BackupChainError(f"Unverified backup {cur.backup_id!r} in restore chain")
        if manifest_exists_fn is not None:
            ok_manifest = bool(manifest_exists_fn(cur))
        elif base_dir is not None:
            ok_manifest = record_has_valid_manifest(base_dir, cur)
        else:
            ok_manifest = bool(cur.manifest_path)
        if not ok_manifest:
            raise BackupChainError(
                f"Backup directory or backup_manifest missing on disk for {cur.backup_id!r}"
            )
        chain.append(cur)
        if cur.kind == "full":
            break
        if not cur.parent_id:
            raise BackupChainError(f"Incremental backup {cur.backup_id!r} is missing parent_id")
        parent = by_id.get(cur.parent_id)
        if parent is None:
            raise BackupChainError(
                f"Missing parent backup {cur.parent_id!r} required by {cur.backup_id!r}"
            )
        cur = parent

    chain.reverse()
    if not chain or chain[0].kind != "full":
        raise BackupChainError(f"Restore chain for {target.backup_id!r} does not start with a full backup")
    return chain


def compute_required_free_bytes(
    *,
    kind: str,
    cluster_size_bytes: int | None = None,
    min_free_gb: float = 0.0,
) -> int:
    """Compute required free bytes on destination filesystem before starting backup."""
    floor = max(DEFAULT_MIN_FREE_BYTES_FLOOR, int(max(0.0, float(min_free_gb)) * 1024 * 1024 * 1024))
    if cluster_size_bytes is None or cluster_size_bytes <= 0:
        return floor
    mult = DEFAULT_FULL_FREE_MULTIPLIER if kind == "full" else DEFAULT_INCR_FREE_MULTIPLIER
    dynamic_req = int(cluster_size_bytes * mult)
    return max(floor, dynamic_req)


def check_free_space(
    target_path: Path,
    *,
    required_bytes: int,
    disk_usage_fn: Callable[[Path], Any] = shutil.disk_usage,
) -> tuple[int, int]:
    """Verify ``target_path``'s filesystem has at least ``required_bytes`` free.

    Returns ``(free_bytes, required_bytes)`` or raises :class:`InsufficientSpaceError`.
    """
    probe = target_path
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    usage = disk_usage_fn(probe)
    free_bytes = int(getattr(usage, "free", 0))
    if free_bytes < required_bytes:
        raise InsufficientSpaceError(
            f"Insufficient free space at {target_path}: "
            f"available={format_human_bytes(free_bytes)} ({free_bytes} bytes), "
            f"required={format_human_bytes(required_bytes)} ({required_bytes} bytes)"
        )
    return free_bytes, required_bytes


def validate_restore_targets(
    *,
    output_dir: Path,
    container_name: str,
    volume_name: str | None = None,
    base_dir: Path | None = None,
    forbidden_containers: Sequence[str] = (),
    forbidden_volumes: Sequence[str] = (),
    existing_containers: Sequence[str] = (),
    existing_volumes: Sequence[str] = (),
) -> None:
    """Refuse any restore target that matches production volumes, containers, or non-empty dirs."""
    clean_container = (container_name or "").strip()
    if not clean_container or not _SAFE_IDENT_RE.fullmatch(clean_container):
        raise RestoreSafetyError(f"Invalid temporary container name: {container_name!r}")

    blocked_containers = {c.strip().lower() for c in DEFAULT_FORBIDDEN_CONTAINER_NAMES}
    blocked_containers.update(c.strip().lower() for c in forbidden_containers if c and c.strip())
    if clean_container.lower() in blocked_containers:
        raise RestoreSafetyError(
            f"Refusing to use protected/production container name: {clean_container!r}"
        )

    existing_c_set = {c.strip().lower() for c in existing_containers if c and c.strip()}
    if clean_container.lower() in existing_c_set:
        raise RestoreSafetyError(
            f"Refusing to reuse existing container name: {clean_container!r}"
        )

    if volume_name is not None:
        clean_vol = volume_name.strip()
        if not clean_vol or not _SAFE_IDENT_RE.fullmatch(clean_vol):
            raise RestoreSafetyError(f"Invalid temporary volume name: {volume_name!r}")
        blocked_vols = {v.strip().lower() for v in DEFAULT_FORBIDDEN_VOLUME_NAMES}
        blocked_vols.update(v.strip().lower() for v in forbidden_volumes if v and v.strip())
        low_vol = clean_vol.lower()
        if low_vol in blocked_vols or any(low_vol.endswith(sfx) for sfx in DEFAULT_FORBIDDEN_VOLUME_SUFFIXES):
            raise RestoreSafetyError(
                f"Refusing to touch protected/production Docker volume: {clean_vol!r}"
            )
        existing_v_set = {v.strip().lower() for v in existing_volumes if v and v.strip()}
        if low_vol in existing_v_set:
            raise RestoreSafetyError(
                f"Refusing to overwrite existing Docker volume: {clean_vol!r}"
            )

    resolved_out = output_dir.resolve(strict=False)
    if str(resolved_out) in DEFAULT_FORBIDDEN_PATHS:
        raise RestoreSafetyError(f"Refusing to restore into protected path: {resolved_out}")
    if base_dir is not None:
        resolved_base = base_dir.resolve(strict=False)
        if resolved_out == resolved_base or resolved_base in resolved_out.parents:
            raise RestoreSafetyError(
                f"Refusing to restore inside backup archive directory {resolved_base}: {resolved_out}"
            )
    if output_dir.is_symlink():
        raise RestoreSafetyError(f"Refusing to restore into symlink: {output_dir}")
    if output_dir.exists():
        if not output_dir.is_dir():
            raise RestoreSafetyError(f"Restore output path exists and is not a directory: {output_dir}")
        if any(output_dir.iterdir()):
            raise RestoreSafetyError(
                f"Restore output directory must be new or empty: {output_dir}"
            )


def detect_host_pg_bin_dir(
    explicit_bin_dir: str | None = None,
    *,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> Path | None:
    """Locate host PostgreSQL >= 18 bin dir containing pg_basebackup, pg_verifybackup, pg_combinebackup."""
    candidates: list[Path] = []
    if explicit_bin_dir and explicit_bin_dir.strip():
        candidates.append(Path(explicit_bin_dir.strip()).expanduser())
    for raw in DEFAULT_HOST_PG_BIN_CANDIDATES:
        candidates.append(Path(raw))
    which_pgb = shutil.which("pg_basebackup")
    if which_pgb:
        candidates.append(Path(which_pgb).resolve().parent)

    required_bins = ("pg_basebackup", "pg_verifybackup", "pg_combinebackup")
    seen: set[Path] = set()
    for cand in candidates:
        if cand in seen or not cand.is_dir():
            continue
        seen.add(cand)
        if not all((cand / b).is_file() and os.access(cand / b, os.X_OK) for b in required_bins):
            continue
        try:
            res = run_fn(
                [str(cand / "pg_basebackup"), "--version"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except Exception:
            continue
        if res.returncode != 0:
            continue
        m = _PG_VERSION_NUM_RE.search(res.stdout or "")
        if m and int(m.group(1)) >= MIN_PG_MAJOR_VERSION:
            return cand
    return None


def probe_docker_bind_mount(
    host_dir: Path,
    *,
    docker_image: str,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> bool:
    """Return True when ``docker run -v <host_dir>:/probe`` sees a file created on host."""
    host_dir.mkdir(parents=True, exist_ok=True)
    sentinel_name = f".mount-probe-{os.getpid()}-{secrets.token_hex(6)}"
    sentinel_host = host_dir / sentinel_name
    try:
        sentinel_host.write_text("ok\n", encoding="utf-8")
        res = run_fn(
            [
                docker_bin,
                "run",
                "--rm",
                "-v",
                f"{host_dir.resolve()}:/probe:ro",
                "--entrypoint",
                "sh",
                docker_image,
                "-c",
                f"test -f /probe/{sentinel_name}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False
    finally:
        sentinel_host.unlink(missing_ok=True)


def inspect_container_image(
    container_name: str,
    *,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    res = run_fn(
        [docker_bin, "inspect", "-f", "{{.Config.Image}}", container_name],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if res.returncode != 0 or not (res.stdout or "").strip():
        raise BackupError(
            f"Cannot inspect PostgreSQL container {container_name!r}: {(res.stderr or '').strip()}"
        )
    return res.stdout.strip()


def list_docker_containers_and_volumes(
    *,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[list[str], list[str]]:
    c_res = run_fn(
        [docker_bin, "ps", "-a", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    v_res = run_fn(
        [docker_bin, "volume", "ls", "--format", "{{.Name}}"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    containers = [ln.strip() for ln in (c_res.stdout or "").splitlines() if ln.strip()] if c_res.returncode == 0 else []
    volumes = [ln.strip() for ln in (v_res.stdout or "").splitlines() if ln.strip()] if v_res.returncode == 0 else []
    return containers, volumes


def inspect_container_volumes(
    container_name: str,
    *,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[str]:
    res = run_fn(
        [docker_bin, "inspect", "-f", "{{range .Mounts}}{{if eq .Type \"volume\"}}{{.Name}}\n{{end}}{{end}}", container_name],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if res.returncode != 0:
        return []
    return [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]


def query_postgres_in_container(
    container_name: str,
    sql: str,
    *,
    pg_user: str = "postgres",
    pg_db: str = "postgres",
    pg_password: str = "",
    docker_bin: str = "docker",
    timeout_s: int = 30,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    cmd = [docker_bin, "exec"]
    env: dict[str, str] | None = None
    if pg_password:
        cmd.extend(["-e", "PGPASSWORD"])
        env = dict(os.environ)
        env["PGPASSWORD"] = pg_password
    cmd.extend([container_name, "psql", "-U", pg_user, "-d", pg_db, "-X", "-v", "ON_ERROR_STOP=1", "-Atc", sql])
    run_kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout_s,
        "check": False,
    }
    if env is not None:
        run_kwargs["env"] = env
    res = run_fn(cmd, **run_kwargs)
    if res.returncode != 0:
        raise BackupError(f"psql query failed on {container_name}: {(res.stderr or res.stdout or '').strip()}")
    return (res.stdout or "").strip()


def resolve_tool_mode(
    requested_mode: str,
    *,
    probe_dir: Path,
    docker_image: str,
    host_pg_bin_dir: str | None = None,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[str, Path | None]:
    """Resolve ``('docker', None)`` or ``('host', Path(<bin_dir>))``."""
    mode = (requested_mode or "auto").strip().lower()
    if mode not in ("auto", "docker", "host"):
        raise ValueError(f"Invalid --tool-mode {requested_mode!r}: expected auto|docker|host")

    if mode == "host":
        found = detect_host_pg_bin_dir(host_pg_bin_dir, run_fn=run_fn)
        if found is None:
            raise BackupError(
                "Host PostgreSQL 18 client tools (pg_basebackup, pg_verifybackup, pg_combinebackup) "
                "were not found; install postgresql@18 or pass --pg-bin-dir."
            )
        return "host", found

    can_bind = probe_docker_bind_mount(
        probe_dir,
        docker_image=docker_image,
        docker_bin=docker_bin,
        run_fn=run_fn,
    )
    if can_bind:
        return "docker", None

    if mode == "docker":
        raise BackupError(
            f"Docker cannot bind-mount {probe_dir}; mount this path into your Docker VM "
            "or install host PostgreSQL 18 client tools and use --tool-mode host."
        )

    # auto fallback: host PG 18+ tools connecting via 127.0.0.1:<pg_port>
    found = detect_host_pg_bin_dir(host_pg_bin_dir, run_fn=run_fn)
    if found is not None:
        return "host", found

    raise BackupError(
        f"Docker cannot bind-mount {probe_dir} and host PostgreSQL 18 client tools were not found. "
        "Install postgresql@18 on the host (e.g. `brew install postgresql@18`) or mount the backup directory in Docker/Colima."
    )


def _tcp_port_open(host: str, port: int, timeout_s: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def build_status_summary(
    records: Sequence[BackupRecord],
    *,
    last_run_at: str | None = None,
    last_run_ok: bool = True,
    last_run_id: str | None = None,
    last_run_kind: str | None = None,
    last_error: str | None = None,
    updated_at: dt.datetime | None = None,
) -> dict[str, Any]:
    """Build the ``status.json`` summary consumed by ``export_ops_status.py``."""
    ts = (updated_at or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    verified = [r for r in records if r.verified]
    verified.sort(
        key=lambda r: (
            parse_iso_utc(r.completed_at or r.created_at) or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
            r.backup_id,
        )
    )
    fulls = [r for r in verified if r.kind == "full"]
    incrs = [r for r in verified if r.kind == "incremental"]
    latest_full = fulls[-1] if fulls else None
    latest_incr = incrs[-1] if incrs else None
    latest_any = verified[-1] if verified else None

    def _compact(rec: BackupRecord | None) -> dict[str, Any] | None:
        if rec is None:
            return None
        return {
            "backup_id": rec.backup_id,
            "kind": rec.kind,
            "tag": rec.tag,
            "chain_full_id": rec.chain_full_id,
            "parent_id": rec.parent_id,
            "completed_at": rec.completed_at,
            "size_bytes": rec.size_bytes,
            "human_size": rec.human_size,
            "verified": rec.verified,
            "verified_at": rec.verified_at,
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": ts.isoformat(timespec="seconds"),
        "last_run_at": last_run_at or (latest_any.completed_at if latest_any else ts.isoformat(timespec="seconds")),
        "last_run_ok": bool(last_run_ok),
        "last_run_id": last_run_id or (latest_any.backup_id if latest_any else None),
        "last_run_kind": last_run_kind or (latest_any.kind if latest_any else None),
        "last_error": last_error,
        "verified_full_count": len(fulls),
        "verified_incremental_count": len(incrs),
        "latest_full": _compact(latest_full),
        "latest_incremental": _compact(latest_incr),
        "latest_verified": _compact(latest_any),
    }


def _run_pg_basebackup(
    *,
    tool_mode: str,
    host_bin_dir: Path | None,
    docker_bin: str,
    docker_image: str,
    pg_container: str,
    base_dir: Path,
    stage_rel_path: str,
    parent_manifest_rel_path: str | None,
    pg_host: str,
    pg_port: int,
    pg_user: str,
    pg_password: str,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> None:
    if tool_mode == "docker":
        inner_args = [
            "pg_basebackup",
            "-h",
            "127.0.0.1",
            "-p",
            "5432",
            "-U",
            pg_user,
            "-Fp",
            "-X",
            "stream",
            "-c",
            "fast",
            "-D",
            f"/backups/{stage_rel_path}",
        ]
        if parent_manifest_rel_path:
            inner_args.append(f"--incremental=/backups/{parent_manifest_rel_path}")
        cmd = [
            docker_bin,
            "run",
            "--rm",
            "--network",
            f"container:{pg_container}",
            "-v",
            f"{base_dir.resolve()}:/backups",
            "-e",
            "PGPASSFILE=/dev/null",
        ]
        run_kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "check": False,
        }
        if pg_password:
            cmd.extend(["-e", "PGPASSWORD"])
            env = dict(os.environ)
            env["PGPASSWORD"] = pg_password
            run_kwargs["env"] = env
        cmd.extend([docker_image, *inner_args])
        res = run_fn(cmd, **run_kwargs)
    else:
        assert host_bin_dir is not None
        if not _tcp_port_open(pg_host, pg_port):
            raise BackupError(
                f"Host PostgreSQL port {pg_host}:{pg_port} is not reachable for host-mode pg_basebackup."
            )
        cmd = [
            str(host_bin_dir / "pg_basebackup"),
            "-h",
            pg_host,
            "-p",
            str(pg_port),
            "-U",
            pg_user,
            "-Fp",
            "-X",
            "stream",
            "-c",
            "fast",
            "-D",
            str(base_dir / stage_rel_path),
        ]
        if parent_manifest_rel_path:
            cmd.append(f"--incremental={base_dir / parent_manifest_rel_path}")
        env = dict(os.environ)
        env["PGPASSFILE"] = "/dev/null"
        if pg_password:
            env["PGPASSWORD"] = pg_password
        res = run_fn(cmd, env=env, capture_output=True, text=True, check=False)

    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise BackupError(f"pg_basebackup failed (rc={res.returncode}): {detail}")


def _run_pg_verifybackup(
    *,
    tool_mode: str,
    host_bin_dir: Path | None,
    docker_bin: str,
    docker_image: str,
    mount_root: Path,
    rel_backup_path: str,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> None:
    if tool_mode == "docker":
        cmd = [
            docker_bin,
            "run",
            "--rm",
            "-v",
            f"{mount_root.resolve()}:/backups:ro",
            docker_image,
            "pg_verifybackup",
            f"/backups/{rel_backup_path}",
        ]
        res = run_fn(cmd, capture_output=True, text=True, check=False)
    else:
        assert host_bin_dir is not None
        cmd = [
            str(host_bin_dir / "pg_verifybackup"),
            str(mount_root / rel_backup_path),
        ]
        res = run_fn(cmd, capture_output=True, text=True, check=False)

    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise BackupError(f"pg_verifybackup failed (rc={res.returncode}): {detail}")


def run_backup(
    *,
    base_dir: Path,
    pg_container: str,
    mode: str = "auto",
    tag: str = "scheduled",
    retain_full_weeks: int = DEFAULT_RETAIN_FULL_WEEKS,
    min_free_gb: float = 0.0,
    tool_mode: str = "auto",
    host_pg_bin_dir: str | None = None,
    pg_host: str = "127.0.0.1",
    pg_port: int = DEFAULT_PG_PORT,
    pg_user: str = "postgres",
    pg_db: str = "postgres",
    pg_password: str = "",
    docker_bin: str = "docker",
    docker_image: str | None = None,
    now: dt.datetime | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    disk_usage_fn: Callable[[Path], Any] = shutil.disk_usage,
) -> dict[str, Any]:
    """Execute one verified full or incremental PostgreSQL 18 physical backup."""
    clean_tag = sanitize_tag(tag)
    base_dir = base_dir.expanduser()
    base_dir.mkdir(parents=True, exist_ok=True)
    (base_dir / META_DIRNAME).mkdir(parents=True, exist_ok=True)
    (base_dir / STAGING_DIRNAME).mkdir(parents=True, exist_ok=True)

    started_utc = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    backup_id = ""
    chosen_kind = ""
    stage_dir: Path | None = None

    with backup_base_lock(base_dir):
        records = load_backup_records(base_dir)
        try:
            decision = decide_backup_kind(
                records,
                base_dir=base_dir,
                mode=mode,
                now=started_utc,
            )
            chosen_kind = decision.kind
            backup_id = make_backup_id(chosen_kind, clean_tag, now=started_utc)
            while (base_dir / backup_id).exists() or (base_dir / META_DIRNAME / f"{backup_id}.json").exists():
                backup_id = f"{backup_id}-{secrets.token_hex(2)}"

            eff_image = docker_image or inspect_container_image(
                pg_container, docker_bin=docker_bin, run_fn=run_fn
            )

            # Query server summarize_wal, pg_version, and total cluster size before copying.
            probe_sql = (
                "SELECT current_setting('summarize_wal') || '|' || "
                "current_setting('server_version_num') || '|' || "
                "COALESCE((SELECT sum(pg_database_size(oid)) FROM pg_database), 0);"
            )
            probe_out = query_postgres_in_container(
                pg_container,
                probe_sql,
                pg_user=pg_user,
                pg_db=pg_db,
                pg_password=pg_password,
                docker_bin=docker_bin,
                run_fn=run_fn,
            )
            parts = probe_out.split("|")
            summarize_wal = parts[0].strip().lower() if len(parts) >= 1 else ""
            server_ver_num = int(parts[1].strip()) if len(parts) >= 2 and parts[1].strip().isdigit() else 180000
            cluster_size_bytes = int(parts[2].strip()) if len(parts) >= 3 and parts[2].strip().isdigit() else None
            pg_major = str(server_ver_num // 10000)

            if server_ver_num < MIN_PG_MAJOR_VERSION * 10000:
                raise BackupError(
                    f"PostgreSQL {MIN_PG_MAJOR_VERSION}+ is required for incremental base backups "
                    f"(server_version_num={server_ver_num})."
                )
            if chosen_kind == "incremental" and summarize_wal != "on":
                raise BackupError(
                    "summarize_wal is off on the PostgreSQL server. Enable it online with: "
                    "psql -c \"ALTER SYSTEM SET summarize_wal = on\" "
                    "-c \"ALTER SYSTEM SET wal_summary_keep_time = '14d'\" -c \"SELECT pg_reload_conf()\" "
                    "(each ALTER SYSTEM in its own -c)."
                )

            req_bytes = compute_required_free_bytes(
                kind=chosen_kind,
                cluster_size_bytes=cluster_size_bytes,
                min_free_gb=min_free_gb,
            )
            check_free_space(base_dir, required_bytes=req_bytes, disk_usage_fn=disk_usage_fn)

            eff_tool_mode, host_bin_dir = resolve_tool_mode(
                tool_mode,
                probe_dir=base_dir / STAGING_DIRNAME,
                docker_image=eff_image,
                host_pg_bin_dir=host_pg_bin_dir,
                docker_bin=docker_bin,
                run_fn=run_fn,
            )

            stage_name = f"{backup_id}.tmp.{os.getpid()}.{secrets.token_hex(3)}"
            stage_rel = f"{STAGING_DIRNAME}/{stage_name}"
            stage_dir = base_dir / stage_rel
            parent_manifest_rel = (
                f"{decision.parent.backup_id}/backup_manifest"
                if decision.parent is not None
                else None
            )

            _run_pg_basebackup(
                tool_mode=eff_tool_mode,
                host_bin_dir=host_bin_dir,
                docker_bin=docker_bin,
                docker_image=eff_image,
                pg_container=pg_container,
                base_dir=base_dir,
                stage_rel_path=stage_rel,
                parent_manifest_rel_path=parent_manifest_rel,
                pg_host=pg_host,
                pg_port=pg_port,
                pg_user=pg_user,
                pg_password=pg_password,
                run_fn=run_fn,
            )

            _run_pg_verifybackup(
                tool_mode=eff_tool_mode,
                host_bin_dir=host_bin_dir,
                docker_bin=docker_bin,
                docker_image=eff_image,
                mount_root=base_dir,
                rel_backup_path=stage_rel,
                run_fn=run_fn,
            )
            verified_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

            final_dir = base_dir / backup_id
            os.replace(stage_dir, final_dir)
            stage_dir = None

            size_bytes = dir_size_bytes(final_dir)
            completed_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            record = BackupRecord(
                backup_id=backup_id,
                kind=chosen_kind,
                tag=clean_tag,
                chain_full_id=decision.chain_full_id or backup_id,
                parent_id=decision.parent.backup_id if decision.parent else None,
                created_at=started_utc.isoformat(timespec="seconds"),
                completed_at=completed_at,
                size_bytes=size_bytes,
                human_size=format_human_bytes(size_bytes),
                verified=True,
                verified_at=verified_at,
                backup_path=str(final_dir.resolve()),
                manifest_path=str((final_dir / "backup_manifest").resolve()),
                pg_version=pg_major,
                tool_mode=eff_tool_mode,
            )
            atomic_write_json(base_dir / META_DIRNAME / f"{backup_id}.json", record.to_dict())

            prune_stats = prune_expired_backups(
                base_dir,
                retain_full_weeks=retain_full_weeks,
                now=dt.datetime.now(dt.timezone.utc),
            )
            updated_records = load_backup_records(base_dir)
            status_payload = build_status_summary(
                updated_records,
                last_run_at=completed_at,
                last_run_ok=True,
                last_run_id=record.backup_id,
                last_run_kind=record.kind,
                last_error=None,
            )
            atomic_write_json(base_dir / STATUS_FILENAME, status_payload, mode=0o644)

            result = record.to_dict()
            result["decision_reason"] = decision.reason
            result["prune"] = prune_stats
            return result
        except Exception as exc:
            err_time = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            try:
                status_payload = build_status_summary(
                    load_backup_records(base_dir),
                    last_run_at=err_time,
                    last_run_ok=False,
                    last_run_id=backup_id or None,
                    last_run_kind=chosen_kind or None,
                    last_error=str(exc)[:300],
                )
                atomic_write_json(base_dir / STATUS_FILENAME, status_payload, mode=0o644)
            except Exception:
                pass
            raise
        finally:
            if stage_dir is not None and stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)


def _run_pg_combinebackup(
    *,
    tool_mode: str,
    host_bin_dir: Path | None,
    docker_bin: str,
    docker_image: str,
    base_dir: Path,
    chain: Sequence[BackupRecord],
    output_dir: Path,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> None:
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    if tool_mode == "docker":
        out_parent = output_dir.parent.resolve()
        out_name = output_dir.name
        cmd = [
            docker_bin,
            "run",
            "--rm",
            "-v",
            f"{base_dir.resolve()}:/backups:ro",
            "-v",
            f"{out_parent}:/restore_parent",
            docker_image,
            "pg_combinebackup",
            *[f"/backups/{r.backup_id}" for r in chain],
            "-o",
            f"/restore_parent/{out_name}",
        ]
        res = run_fn(cmd, capture_output=True, text=True, check=False)
    else:
        assert host_bin_dir is not None
        cmd = [
            str(host_bin_dir / "pg_combinebackup"),
            *[str(record_backup_dir(base_dir, r)) for r in chain],
            "-o",
            str(output_dir),
        ]
        res = run_fn(cmd, capture_output=True, text=True, check=False)

    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise BackupError(f"pg_combinebackup failed (rc={res.returncode}): {detail}")


def _copy_dir_into_temp_volume(
    source_dir: Path,
    volume_name: str,
    *,
    docker_image: str,
    docker_bin: str = "docker",
) -> None:
    create_res = subprocess.run(
        [docker_bin, "volume", "create", volume_name],
        capture_output=True,
        text=True,
        check=False,
    )
    if create_res.returncode != 0:
        raise BackupError(f"Failed to create temporary volume {volume_name}: {create_res.stderr.strip()}")

    tar_proc = subprocess.Popen(
        ["tar", "-C", str(source_dir), "-cf", "-", "."],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    docker_proc = subprocess.Popen(
        [
            docker_bin,
            "run",
            "--rm",
            "-i",
            "-v",
            f"{volume_name}:/pgdata",
            "--entrypoint",
            "sh",
            docker_image,
            "-c",
            "tar -xf - -C /pgdata && chown -R postgres:postgres /pgdata && chmod 700 /pgdata",
        ],
        stdin=tar_proc.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert tar_proc.stdout is not None
    tar_proc.stdout.close()
    _d_out, d_err = docker_proc.communicate()
    t_err = tar_proc.stderr.read() if tar_proc.stderr else b""
    tar_rc = tar_proc.wait()
    if tar_rc != 0 or docker_proc.returncode != 0:
        subprocess.run([docker_bin, "volume", "rm", "-f", volume_name], capture_output=True, check=False)
        raise BackupError(
            f"Failed loading restored data into temporary volume {volume_name}: "
            f"tar_rc={tar_rc} ({t_err.decode(errors='replace').strip()}), "
            f"docker_rc={docker_proc.returncode} ({d_err.decode(errors='replace').strip()})"
        )


def _wait_for_temp_postgres_ready(
    container_name: str,
    *,
    pg_user: str,
    pg_db: str,
    pg_password: str,
    timeout_s: int,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> None:
    deadline = time.monotonic() + max(5, int(timeout_s))
    last_err = ""
    while time.monotonic() < deadline:
        inspect = run_fn(
            [docker_bin, "inspect", "-f", "{{.State.Running}}", container_name],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if inspect.returncode != 0 or inspect.stdout.strip() != "true":
            logs = run_fn(
                [docker_bin, "logs", "--tail", "40", container_name],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            raise BackupError(
                f"Temporary restore container {container_name} stopped during startup: "
                f"{(logs.stderr or logs.stdout or '').strip()}"
            )
        try:
            out = query_postgres_in_container(
                container_name,
                "SELECT CASE WHEN pg_is_in_recovery() THEN 'recovering' ELSE 'ready' END || '|1';",
                pg_user=pg_user,
                pg_db=pg_db,
                pg_password=pg_password,
                docker_bin=docker_bin,
                timeout_s=10,
                run_fn=run_fn,
            )
            if out == "ready|1":
                return
            last_err = f"still in recovery ({out})"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(1.0)
    raise BackupError(
        f"Timed out after {timeout_s}s waiting for temporary container {container_name} to accept queries: {last_err}"
    )


def collect_major_table_counts(
    container_name: str,
    *,
    pg_user: str = "postgres",
    pg_db: str = "postgres",
    pg_password: str = "",
    limit: int = 30,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[dict[str, Any]]:
    """Query exact row counts for up to ``limit`` major public tables (always including alembic_version*)."""
    list_sql = (
        "SELECT tablename FROM ("
        "  SELECT c.relname AS tablename, "
        "         (CASE WHEN c.relname IN ('alembic_version', 'alembic_version_dalton') THEN 1 ELSE 0 END) AS is_ver, "
        "         pg_total_relation_size(c.oid) AS total_bytes "
        "  FROM pg_class c "
        "  JOIN pg_namespace n ON n.oid = c.relnamespace "
        "  WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') "
        "  ORDER BY is_ver DESC, total_bytes DESC, c.relname ASC "
        f"  LIMIT {max(1, int(limit))}"
        ") t;"
    )
    raw_tables = query_postgres_in_container(
        container_name,
        list_sql,
        pg_user=pg_user,
        pg_db=pg_db,
        pg_password=pg_password,
        docker_bin=docker_bin,
        timeout_s=30,
        run_fn=run_fn,
    )
    tables = [t.strip() for t in raw_tables.splitlines() if t.strip()]
    rows: list[dict[str, Any]] = []
    for tbl in tables:
        safe_ident = tbl.replace('"', '""')
        cnt_str = query_postgres_in_container(
            container_name,
            f'SELECT count(*) FROM public."{safe_ident}";',
            pg_user=pg_user,
            pg_db=pg_db,
            pg_password=pg_password,
            docker_bin=docker_bin,
            timeout_s=120,
            run_fn=run_fn,
        )
        rows.append({"table": tbl, "row_count": int(cnt_str.strip() or "0")})
    return rows


def run_restore(
    *,
    base_dir: Path,
    output_dir: Path | None = None,
    target_id: str | None = None,
    container_name: str | None = None,
    volume_name: str | None = None,
    docker_image: str = "dalton-postgres:18-pgvector",
    source_pg_container: str | None = None,
    pg_user: str = "postgres",
    pg_db: str = "postgres",
    pg_password: str = "",
    tool_mode: str = "auto",
    host_pg_bin_dir: str | None = None,
    ready_timeout_s: int = DEFAULT_READY_TIMEOUT_S,
    cleanup: bool = False,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Combine a full+incremental chain into a new directory and start a temporary PostgreSQL container."""
    base_dir = base_dir.expanduser()
    records = load_backup_records(base_dir)
    chain = resolve_restore_chain(records, base_dir=base_dir, target_id=target_id)
    target = chain[-1]

    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%SZ")
    rand_id = secrets.token_hex(3)
    eff_container = container_name or f"dalton-pg-restore-{stamp.lower()}-{rand_id}"
    eff_output = (
        output_dir.expanduser()
        if output_dir is not None
        else Path(tempfile.gettempdir()) / f"dalton-pg-restore-{target.backup_id}-{stamp}-{rand_id}"
    )

    forbidden_containers: list[str] = []
    forbidden_volumes: list[str] = []
    if source_pg_container:
        forbidden_containers.append(source_pg_container)
        forbidden_volumes.extend(
            inspect_container_volumes(source_pg_container, docker_bin=docker_bin, run_fn=run_fn)
        )
    existing_containers, existing_volumes = list_docker_containers_and_volumes(
        docker_bin=docker_bin, run_fn=run_fn
    )

    temp_volume_name = (volume_name or "").strip() or f"dalton-pg-restore-vol-{stamp.lower()}-{rand_id}"
    validate_restore_targets(
        output_dir=eff_output,
        container_name=eff_container,
        volume_name=temp_volume_name,
        base_dir=base_dir,
        forbidden_containers=forbidden_containers,
        forbidden_volumes=forbidden_volumes,
        existing_containers=existing_containers,
        existing_volumes=existing_volumes,
    )

    eff_output.parent.mkdir(parents=True, exist_ok=True)
    # Check both base_dir and output_dir.parent for docker bind-mount support.
    can_bind_base = probe_docker_bind_mount(
        base_dir / STAGING_DIRNAME,
        docker_image=docker_image,
        docker_bin=docker_bin,
        run_fn=run_fn,
    )
    can_bind_out = probe_docker_bind_mount(
        eff_output.parent,
        docker_image=docker_image,
        docker_bin=docker_bin,
        run_fn=run_fn,
    )
    requested_mode = (tool_mode or "auto").strip().lower()
    if requested_mode == "docker":
        if not (can_bind_base and can_bind_out):
            raise BackupError(
                f"Docker cannot bind-mount {base_dir} and/or {eff_output.parent}; "
                "use --tool-mode host or choose a Docker-mountable output directory."
            )
        eff_tool_mode, host_bin_dir = "docker", None
    elif requested_mode == "host":
        eff_tool_mode, host_bin_dir = resolve_tool_mode(
            "host",
            probe_dir=eff_output.parent,
            docker_image=docker_image,
            host_pg_bin_dir=host_pg_bin_dir,
            docker_bin=docker_bin,
            run_fn=run_fn,
        )
    else:
        if can_bind_base and can_bind_out:
            eff_tool_mode, host_bin_dir = "docker", None
        else:
            host_bin_dir = detect_host_pg_bin_dir(host_pg_bin_dir, run_fn=run_fn)
            if host_bin_dir is None:
                raise BackupError(
                    "Docker cannot bind-mount backup/output directories and host PostgreSQL 18 "
                    "client tools were not found."
                )
            eff_tool_mode = "host"

    _run_pg_combinebackup(
        tool_mode=eff_tool_mode,
        host_bin_dir=host_bin_dir,
        docker_bin=docker_bin,
        docker_image=docker_image,
        base_dir=base_dir,
        chain=chain,
        output_dir=eff_output,
        run_fn=run_fn,
    )

    # Verify the combined backup directory before booting PostgreSQL.
    _run_pg_verifybackup(
        tool_mode=eff_tool_mode,
        host_bin_dir=host_bin_dir,
        docker_bin=docker_bin,
        docker_image=docker_image,
        mount_root=eff_output.parent,
        rel_backup_path=eff_output.name,
        run_fn=run_fn,
    )

    used_temp_volume: str | None = None
    container_started = False
    try:
        if can_bind_out:
            mount_arg = f"{eff_output.resolve()}:/var/lib/postgresql/data"
        else:
            _copy_dir_into_temp_volume(
                eff_output,
                temp_volume_name,
                docker_image=docker_image,
                docker_bin=docker_bin,
            )
            used_temp_volume = temp_volume_name
            mount_arg = f"{temp_volume_name}:/var/lib/postgresql/data"

        start_res = run_fn(
            [
                docker_bin,
                "run",
                "-d",
                "--name",
                eff_container,
                "-e",
                "PGDATA=/var/lib/postgresql/data",
                "-v",
                mount_arg,
                docker_image,
                "postgres",
                "-c",
                "archive_mode=off",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if start_res.returncode != 0:
            raise BackupError(
                f"Failed to start temporary PostgreSQL container {eff_container}: "
                f"{(start_res.stderr or start_res.stdout or '').strip()}"
            )
        container_started = True

        _wait_for_temp_postgres_ready(
            eff_container,
            pg_user=pg_user,
            pg_db=pg_db,
            pg_password=pg_password,
            timeout_s=ready_timeout_s,
            docker_bin=docker_bin,
            run_fn=run_fn,
        )
        table_counts = collect_major_table_counts(
            eff_container,
            pg_user=pg_user,
            pg_db=pg_db,
            pg_password=pg_password,
            docker_bin=docker_bin,
            run_fn=run_fn,
        )
        result = {
            "target_backup_id": target.backup_id,
            "chain": [r.backup_id for r in chain],
            "combined_dir": str(eff_output.resolve()),
            "container_name": eff_container,
            "temp_volume": used_temp_volume,
            "tool_mode": eff_tool_mode,
            "cleaned_up": bool(cleanup),
            "tables": table_counts,
        }
        return result
    finally:
        if cleanup or not container_started:
            if container_started:
                run_fn([docker_bin, "rm", "-f", eff_container], capture_output=True, text=True, check=False)
            if used_temp_volume:
                run_fn([docker_bin, "volume", "rm", "-f", used_temp_volume], capture_output=True, text=True, check=False)


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def _cmd_backup(args: argparse.Namespace) -> int:
    result = run_backup(
        base_dir=Path(args.base_dir),
        pg_container=args.pg_container,
        mode=args.mode,
        tag=args.tag,
        retain_full_weeks=int(args.retain_full_weeks),
        min_free_gb=float(args.min_free_gb),
        tool_mode=args.tool_mode,
        host_pg_bin_dir=args.pg_bin_dir or None,
        pg_host=args.pg_host,
        pg_port=int(args.pg_port),
        pg_user=args.pg_user,
        pg_db=args.pg_db,
        pg_password=os.environ.get("PGPASSWORD", ""),
        docker_image=args.docker_image or None,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    result = run_restore(
        base_dir=Path(args.base_dir),
        output_dir=Path(args.output_dir) if args.output_dir else None,
        target_id=args.target or None,
        container_name=args.container_name or None,
        volume_name=args.volume_name or None,
        docker_image=args.docker_image,
        source_pg_container=args.source_pg_container or None,
        pg_user=args.pg_user,
        pg_db=args.pg_db,
        pg_password=os.environ.get("PGPASSWORD", ""),
        tool_mode=args.tool_mode,
        host_pg_bin_dir=args.pg_bin_dir or None,
        ready_timeout_s=int(args.ready_timeout),
        cleanup=bool(args.cleanup),
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    records = load_backup_records(Path(args.base_dir))
    print(json.dumps([r.to_dict() for r in records], ensure_ascii=False, indent=2))
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="PostgreSQL 18 incremental physical backup & restore library CLI"
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_bak = sub.add_parser("backup", help="Run one full or incremental base backup")
    p_bak.add_argument("--base-dir", required=True)
    p_bak.add_argument("--pg-container", required=True)
    p_bak.add_argument("--mode", default="auto", choices=("auto", "full", "incremental"))
    p_bak.add_argument("--tag", default="scheduled")
    p_bak.add_argument("--retain-full-weeks", type=int, default=DEFAULT_RETAIN_FULL_WEEKS)
    p_bak.add_argument("--min-free-gb", type=float, default=0.0)
    p_bak.add_argument("--tool-mode", default="auto", choices=("auto", "docker", "host"))
    p_bak.add_argument("--pg-bin-dir", default="")
    p_bak.add_argument("--pg-host", default="127.0.0.1")
    p_bak.add_argument("--pg-port", type=int, default=DEFAULT_PG_PORT)
    p_bak.add_argument("--pg-user", default="postgres")
    p_bak.add_argument("--pg-db", default="postgres")
    p_bak.add_argument("--docker-image", default="")
    p_bak.set_defaults(func=_cmd_backup)

    p_res = sub.add_parser("restore", help="Combine backups and boot a temporary restore container")
    p_res.add_argument("--base-dir", required=True)
    p_res.add_argument("--output-dir", default="")
    p_res.add_argument("--target", default="")
    p_res.add_argument("--container-name", default="")
    p_res.add_argument("--volume-name", default="")
    p_res.add_argument("--docker-image", default="dalton-postgres:18-pgvector")
    p_res.add_argument("--source-pg-container", default="")
    p_res.add_argument("--pg-user", default="postgres")
    p_res.add_argument("--pg-db", default="postgres")
    p_res.add_argument("--tool-mode", default="auto", choices=("auto", "docker", "host"))
    p_res.add_argument("--pg-bin-dir", default="")
    p_res.add_argument("--ready-timeout", type=int, default=DEFAULT_READY_TIMEOUT_S)
    p_res.add_argument("--cleanup", action="store_true")
    p_res.set_defaults(func=_cmd_restore)

    p_ls = sub.add_parser("list", help="List recorded backups as JSON")
    p_ls.add_argument("--base-dir", required=True)
    p_ls.set_defaults(func=_cmd_list)

    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(list(argv) if argv is not None else None)
    try:
        return int(args.func(args))
    except BackupError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
