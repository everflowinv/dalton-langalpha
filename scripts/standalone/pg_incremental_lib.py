#!/usr/bin/env python3
"""Shared PostgreSQL 18 incremental physical backup & restore library.

Stdlib-only Python 3 so standalone core deployments and managed host wrappers
share one implementation with zero third-party dependencies.

Directory layout under ``base_dir`` (e.g. ``<work-dir>/backups/pg-base`` or an
external disk mount configured via ``DALTON_PG_BASE_BACKUP_DIR``):
- ``full-<YYYYMMDD-HHMMSSZ>[-<tag>]/``: verified plain-format full base backup
- ``incr-<YYYYMMDD-HHMMSSZ>[-<tag>]/``: verified plain-format incremental backup
- ``meta/<backup_id>.json``: atomic per-backup metadata (kept outside the backup
  directory so ``pg_verifybackup`` sees a clean PostgreSQL backup tree)
- ``status.json``: atomic latest summary consumed by ops status exporters
- ``.staging/``: same-volume staging area for atomic promotion
- ``.pg-basebackup.lock``: ``fcntl.flock`` coordinating exclusive backup/prune
  and shared restore reads
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import dataclasses
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import time
from typing import Any, Callable, Iterator, Mapping, Sequence

SCHEMA_VERSION = 1
DEFAULT_RETAIN_FULL_COUNT = 2
DEFAULT_RETAIN_FULL_WEEKS = DEFAULT_RETAIN_FULL_COUNT  # backward-compatible alias
DEFAULT_BACKUP_FREE_MULTIPLIER = 1.20
DEFAULT_FULL_FREE_MULTIPLIER = DEFAULT_BACKUP_FREE_MULTIPLIER
DEFAULT_INCR_FREE_MULTIPLIER = DEFAULT_BACKUP_FREE_MULTIPLIER
DEFAULT_RESTORE_FREE_MULTIPLIER = 1.20
DEFAULT_MIN_FREE_BYTES_FLOOR = 64 * 1024 * 1024  # 64 MiB safety floor
DEFAULT_READY_TIMEOUT_S = 180
DEFAULT_PG_PORT = 5432
MIN_PG_MAJOR_VERSION = 18

LOCK_FILENAME = ".pg-basebackup.lock"
META_DIRNAME = "meta"
STAGING_DIRNAME = ".staging"
STATUS_FILENAME = "status.json"
RESTORE_RUNS_DIRNAME = ".runs"
RESTORE_RUN_LABEL_KEY = "dalton.pg_restore_run"
RESTORE_SCOPE_NOTE = (
    "本恢复结果仅包含 PostgreSQL 数据库，用于部署前还原点核验与快速数据库恢复；"
    "整机灾难恢复请以「数据库 + 对象存储」一致性备份集为准。"
)

# Generic non-deployment-specific safeguards; live container & compose-project mounts are collected dynamically.
DEFAULT_FORBIDDEN_CONTAINER_NAMES: frozenset[str] = frozenset({"postgres"})
DEFAULT_FORBIDDEN_VOLUME_NAMES: frozenset[str] = frozenset()
DEFAULT_FORBIDDEN_VOLUME_SUFFIXES: tuple[str, ...] = (
    "_postgresql-data",
    "-postgresql-data",
    "_pgdata",
    "-pgdata",
)
DEFAULT_FORBIDDEN_PATHS: frozenset[str] = frozenset(
    {
        "/",
        "/var",
        "/var/lib",
        "/var/lib/postgresql",
        "/var/lib/postgresql/data",
    }
)

_SAFE_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
_SAFE_BACKUP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_PG_VERSION_NUM_RE = re.compile(r"(\d+)(?:\.\d+)?")
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")

DEFAULT_HOST_PG_BIN_CANDIDATES: tuple[str, ...] = (
    "/opt/homebrew/opt/postgresql@18/bin",
    "/usr/local/opt/postgresql@18/bin",
    "/usr/lib/postgresql/18/bin",
    "/usr/pgsql-18/bin",
)


class BackupError(RuntimeError):
    """Base error for PostgreSQL incremental physical backup/restore."""


class InsufficientSpaceError(BackupError):
    """Raised when the destination filesystem lacks required free space."""


class RestoreSafetyError(BackupError):
    """Raised when a restore target threatens production data or containers."""


class BackupChainError(BackupError):
    """Raised when an incremental backup chain is missing, broken, or inconsistent."""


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
    system_identifier: str = ""
    manifest_sha256: str = ""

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
            "system_identifier": self.system_identifier,
            "manifest_sha256": self.manifest_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BackupRecord:
        backup_id = str(data.get("backup_id") or "").strip()
        kind = str(data.get("kind") or "").strip().lower()
        if not backup_id or not _SAFE_BACKUP_ID_RE.fullmatch(backup_id) or kind not in ("full", "incremental"):
            raise ValueError(f"Invalid backup metadata record: backup_id={backup_id!r}, kind={kind!r}")
        chain_full_id = str(data.get("chain_full_id") or (backup_id if kind == "full" else "")).strip()
        if not chain_full_id or not _SAFE_BACKUP_ID_RE.fullmatch(chain_full_id):
            raise ValueError(f"Invalid chain_full_id for backup {backup_id!r}: {chain_full_id!r}")
        raw_parent = data.get("parent_id")
        parent_id = str(raw_parent).strip() if raw_parent else None
        if parent_id is not None and not _SAFE_BACKUP_ID_RE.fullmatch(parent_id):
            raise ValueError(f"Invalid parent_id for backup {backup_id!r}: {parent_id!r}")
        raw_size = data.get("size_bytes", 0)
        if isinstance(raw_size, bool) or (isinstance(raw_size, float) and not math.isfinite(raw_size)):
            raise ValueError(f"Invalid size_bytes for backup {backup_id!r}")
        size_bytes = max(0, int(raw_size or 0))
        raw_verified = data.get("verified", False)
        if not isinstance(raw_verified, bool):
            raise ValueError(
                f"Invalid verified flag for backup {backup_id!r}: expected boolean, got {raw_verified!r}"
            )
        raw_sha = data.get("manifest_sha256", "")
        if raw_sha is None:
            manifest_sha256 = ""
        elif isinstance(raw_sha, str):
            manifest_sha256 = raw_sha.strip().lower()
            if manifest_sha256 and not _SHA256_HEX_RE.fullmatch(manifest_sha256):
                raise ValueError(f"Invalid manifest_sha256 for backup {backup_id!r}: {raw_sha!r}")
        else:
            raise ValueError(f"Invalid manifest_sha256 type for backup {backup_id!r}: {type(raw_sha).__name__}")
        return cls(
            backup_id=backup_id,
            kind=kind,
            tag=str(data.get("tag") or "scheduled").strip(),
            chain_full_id=chain_full_id,
            parent_id=parent_id,
            created_at=str(data.get("created_at") or "").strip(),
            completed_at=str(data.get("completed_at") or data.get("created_at") or "").strip(),
            size_bytes=size_bytes,
            human_size=str(data.get("human_size") or format_human_bytes(size_bytes)),
            verified=raw_verified,
            verified_at=str(data["verified_at"]).strip() if data.get("verified_at") else None,
            backup_path=str(data.get("backup_path") or "").strip(),
            manifest_path=str(data.get("manifest_path") or "").strip(),
            pg_version=str(data.get("pg_version") or "18").strip(),
            tool_mode=str(data.get("tool_mode") or "docker").strip(),
            system_identifier=str(data.get("system_identifier") or "").strip(),
            manifest_sha256=manifest_sha256,
        )


@dataclasses.dataclass(frozen=True)
class BackupDecision:
    """Result of deciding whether the next run should be full or incremental."""

    kind: str  # "full" | "incremental"
    reason: str
    parent: BackupRecord | None = None
    chain_full_id: str | None = None
    chain_system_identifier: str = ""


@dataclasses.dataclass(frozen=True)
class PrunePlan:
    """Directories and metadata files selected for retention pruning (child-first order)."""

    prune_ids: tuple[str, ...]
    keep_ids: tuple[str, ...]
    pruned_full_ids: tuple[str, ...]
    kept_full_ids: tuple[str, ...]
    warnings: tuple[str, ...] = ()


def canonicalize_no_tilde_path(
    raw: Path | str,
    *,
    label: str = "path",
    error_cls: type[BackupError] = RestoreSafetyError,
) -> Path:
    """Reject literal ``~`` paths and symlink components, returning one canonical absolute path."""
    text = str(raw or "").strip()
    if not text:
        raise error_cls(f"{label} 不能为空")
    if text == "~" or text.startswith("~/") or text.startswith("~\\") or (
        text.startswith("~") and "/" in text.split("/", 1)[0] or text.startswith("~")
    ):
        raise error_cls(f"{label} 拒绝使用 ~ 相对家目录路径，请使用明确绝对路径：{text!r}")
    p = Path(text)
    if not p.is_absolute():
        p = Path.cwd() / p
    # Check every existing prefix component for symlinks so callers verify and execute on the exact same real path.
    check = p
    missing_parts: list[str] = []
    while not check.exists():
        if check.is_symlink():
            raise error_cls(f"{label} 包含符号链接，拒绝继续：{check}")
        parent = check.parent
        if parent == check:
            break
        missing_parts.append(check.name)
        check = parent
    if check.is_symlink():
        raise error_cls(f"{label} 为符号链接，拒绝继续：{check}")
    real_base = Path(os.path.realpath(str(check)))
    out = real_base
    for part in reversed(missing_parts):
        out = out / part
    return out


def validate_backup_id(backup_id: str) -> str:
    clean = str(backup_id or "").strip()
    if not _SAFE_BACKUP_ID_RE.fullmatch(clean) or clean in (".", ".."):
        raise BackupChainError(f"Unsafe backup_id: {backup_id!r}")
    return clean


def safe_child_path(parent: Path, child_name: str) -> Path:
    """Return ``parent / child_name`` guaranteed to stay strictly inside ``parent``."""
    clean = validate_backup_id(child_name)
    resolved_parent = parent.resolve(strict=False)
    candidate = (resolved_parent / clean).resolve(strict=False)
    try:
        candidate.relative_to(resolved_parent)
    except ValueError as exc:
        raise BackupChainError(f"Path escapes base directory {resolved_parent}: {child_name!r}") from exc
    if candidate == resolved_parent:
        raise BackupChainError(f"Invalid child path equal to base directory: {child_name!r}")
    return parent / clean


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


def compute_file_sha256(path: Path) -> str:
    """Return lowercase 64-char hex SHA-256 digest of ``path``."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _open_lock_file_nofollow(
    lock_path: Path,
    *,
    create: bool,
    error_cls: type[BackupError] = BackupError,
) -> int:
    """Open ``lock_path`` with ``O_NOFOLLOW`` and verify it is a regular file."""
    flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    if create:
        flags |= os.O_RDWR | os.O_CREAT
    else:
        flags |= os.O_RDONLY
    try:
        fd = os.open(str(lock_path), flags, 0o600)
    except OSError as exc:
        raise error_cls(
            f"无法安全打开锁文件 {lock_path}（缺失、为符号链接或权限异常）：{exc}"
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise error_cls(f"锁文件必须为普通文件，拒绝继续：{lock_path}")
    except Exception:
        os.close(fd)
        raise
    return fd


@contextmanager
def backup_base_lock(base_dir: Path, *, exclusive: bool = True) -> Iterator[Path]:
    """Acquire ``fcntl.flock`` on ``base_dir/.pg-basebackup.lock`` using ``O_NOFOLLOW``."""
    base_dir.mkdir(parents=True, exist_ok=True)
    lock_path = base_dir / LOCK_FILENAME
    lock_mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    fd = _open_lock_file_nofollow(lock_path, create=True, error_cls=BackupError)
    try:
        fcntl.flock(fd, lock_mode)
        try:
            yield lock_path
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def archive_shared_lock(base_dir: Path) -> Iterator[Path]:
    """Acquire a strictly read-only shared lock on ``base_dir/.pg-basebackup.lock``.

    Opens with ``O_RDONLY | O_NOFOLLOW`` and verifies a regular file (never creates or writes
    anything on disk). Raises :class:`RestoreSafetyError` if the lock file is missing, a symlink,
    not a regular file, or cannot be locked.
    """
    base_lock_path = base_dir / LOCK_FILENAME
    bfd = _open_lock_file_nofollow(base_lock_path, create=False, error_cls=RestoreSafetyError)
    try:
        try:
            fcntl.flock(bfd, fcntl.LOCK_SH)
        except OSError as exc:
            raise RestoreSafetyError(f"无法获取备份归档共享锁 {base_lock_path}：{exc}") from exc
        try:
            yield base_lock_path
        finally:
            fcntl.flock(bfd, fcntl.LOCK_UN)
    finally:
        os.close(bfd)


@contextmanager
def restore_root_lock(restore_root: Path) -> Iterator[Path]:
    """Acquire a shared lock on ``restore_root/.pg-basebackup.lock`` after ``restore_root`` is validated."""
    restore_lock_path = restore_root / LOCK_FILENAME
    rfd = _open_lock_file_nofollow(restore_lock_path, create=True, error_cls=RestoreSafetyError)
    try:
        try:
            fcntl.flock(rfd, fcntl.LOCK_SH)
        except OSError as exc:
            raise RestoreSafetyError(f"无法获取恢复根目录锁 {restore_lock_path}：{exc}") from exc
        try:
            yield restore_lock_path
        finally:
            fcntl.flock(rfd, fcntl.LOCK_UN)
    finally:
        os.close(rfd)


@contextmanager
def restore_locks(restore_root: Path, base_dir: Path) -> Iterator[Path]:
    """Acquire read-only shared lock on ``base_dir`` first, then restore lock inside ``restore_root``."""
    with archive_shared_lock(base_dir):
        with restore_root_lock(restore_root) as restore_lock_path:
            yield restore_lock_path


def _scan_backup_metadata(
    base_dir: Path,
) -> tuple[list[BackupRecord], list[str], set[str], list[str]]:
    """Load valid backup records while tracking corrupt metadata, missing metadata, and unattributed issues.

    Returns ``(records, warnings, protected_ids, unattributed_issues)``.
    Whenever an incremental backup's metadata is missing or corrupt:
    - If its ``chain_full_id`` or ``parent_id`` can be recovered and resolved to a known record,
      the owning chain (parent incrementals and root full) is protected and a warning is emitted.
    - If chain ownership cannot be determined, the issue is recorded in ``unattributed_issues``
      so retention pruning pauses completely rather than risking deletion of an ancestor.
    """
    meta_dir = base_dir / META_DIRNAME
    records: list[BackupRecord] = []
    warnings: list[str] = []
    protected_ids: set[str] = set()
    unattributed_issues: list[str] = []
    valid_ids: set[str] = set()
    attributed_meta_stems: set[str] = set()
    partial_links: list[tuple[str, str | None, str | None]] = []

    if meta_dir.is_dir():
        for path in sorted(meta_dir.glob("*.json")):
            try:
                is_reg = path.is_file() and not path.is_symlink()
            except OSError as exc:
                issue = f"corrupt_meta_entry:{path}:OSError:{exc}"
                warnings.append(issue)
                protected_ids.add(path.stem)
                if not path.stem.startswith("full-"):
                    unattributed_issues.append(issue)
                continue
            if not is_reg:
                issue = f"corrupt_meta_entry:{path.name}:not_regular_file"
                warnings.append(issue)
                protected_ids.add(path.stem)
                if not path.stem.startswith("full-"):
                    unattributed_issues.append(issue)
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(raw, Mapping):
                    raise ValueError("metadata is not a JSON object")
                rec = BackupRecord.from_dict(raw)
                records.append(rec)
                valid_ids.add(rec.backup_id)
            except Exception as exc:
                issue = f"corrupt_meta:{path.name}:{type(exc).__name__}"
                warnings.append(issue)
                protected_ids.add(path.stem)
                p_kind = ""
                p_chain: str | None = None
                p_parent: str | None = None
                try:
                    partial = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(partial, Mapping):
                        raw_kind = partial.get("kind")
                        if isinstance(raw_kind, str):
                            p_kind = raw_kind.strip().lower()
                        for k in ("backup_id", "chain_full_id", "parent_id"):
                            v = partial.get(k)
                            if isinstance(v, str) and v.strip():
                                protected_ids.add(v.strip())
                        raw_chain = partial.get("chain_full_id")
                        if isinstance(raw_chain, str) and raw_chain.strip():
                            p_chain = raw_chain.strip()
                        raw_parent = partial.get("parent_id")
                        if isinstance(raw_parent, str) and raw_parent.strip():
                            p_parent = raw_parent.strip()
                except Exception:
                    pass

                is_full_root = (
                    (p_kind == "full" or (not p_kind and path.stem.startswith("full-")))
                    and not p_parent
                )
                if is_full_root:
                    attributed_meta_stems.add(path.stem)
                elif p_chain or p_parent:
                    partial_links.append((path.name, p_chain, p_parent))
                    attributed_meta_stems.add(path.stem)
                else:
                    unattributed_issues.append(f"corrupt_meta_unattributed:{path.name}")

    # Verify any partial incremental links actually resolve to a known record or full ID;
    # if neither chain_full_id nor parent_id matches any valid record, pause pruning defensively.
    valid_full_ids = {r.backup_id for r in records if r.kind == "full"}
    for fname, p_chain, p_parent in partial_links:
        resolved_chain = bool(p_chain and p_chain in valid_full_ids)
        resolved_parent = bool(p_parent and p_parent in valid_ids)
        if not (resolved_chain or resolved_parent):
            unattributed_issues.append(f"corrupt_meta_unresolved_chain:{fname}")

    if base_dir.is_dir():
        for entry in sorted(base_dir.iterdir()):
            name = entry.name
            if name in (META_DIRNAME, STAGING_DIRNAME, STATUS_FILENAME, LOCK_FILENAME) or name in valid_ids:
                continue
            is_named_backup = name.startswith("full-") or name.startswith("incr-")
            is_manifest_dir = False
            if not is_named_backup:
                try:
                    is_manifest_dir = (
                        entry.is_dir()
                        and not entry.is_symlink()
                        and (entry / "backup_manifest").is_file()
                    )
                except OSError as exc:
                    issue = f"unreadable_backup_entry:{entry}:OSError:{exc}"
                    warnings.append(issue)
                    protected_ids.add(name)
                    unattributed_issues.append(issue)
                    continue
            if is_named_backup or is_manifest_dir:
                issue = f"missing_meta_for_backup_dir:{name}"
                warnings.append(issue)
                protected_ids.add(name)
                if not name.startswith("full-") and name not in attributed_meta_stems:
                    unattributed_issues.append(issue)

    records.sort(key=lambda r: (r.completed_at or r.created_at, r.backup_id))
    return records, warnings, protected_ids, unattributed_issues


def load_backup_records_with_errors(
    base_dir: Path,
) -> tuple[list[BackupRecord], list[str], set[str]]:
    """Load valid backup records while tracking corrupt metadata and unindexed backup directories.

    Returns ``(records, warnings, protected_ids)`` so retention pruning never deletes backups
    whose owning full metadata or sibling metadata is missing/corrupt.
    """
    records, warnings, protected_ids, _unattributed = _scan_backup_metadata(base_dir)
    return records, warnings, protected_ids


def load_backup_records(base_dir: Path) -> list[BackupRecord]:
    """Load all valid backup metadata records under ``base_dir/meta/``, sorted oldest-first."""
    records, _warnings, _protected = load_backup_records_with_errors(base_dir)
    return records


def record_backup_dir(base_dir: Path, record: BackupRecord) -> Path:
    """Resolve the on-disk directory for ``record`` strictly inside ``base_dir``."""
    return safe_child_path(base_dir, record.backup_id)


def check_record_manifest_status(base_dir: Path, record: BackupRecord) -> tuple[bool, str | None]:
    """Verify a backup's on-disk directory and ``backup_manifest`` SHA-256 without raising on I/O or parse errors.

    Returns ``(True, None)`` when intact, or ``(False, detail_with_path)`` whenever path resolution,
    file status checks (``stat`` / symlink), digest parsing, or manifest reads fail.
    """
    manifest_hint = base_dir / record.backup_id / "backup_manifest"
    try:
        bdir = record_backup_dir(base_dir, record)
        manifest = bdir / "backup_manifest"
        manifest_hint = manifest
        if bdir.is_symlink() or not bdir.is_dir():
            return False, f"path={bdir}:missing_or_not_dir"
        if manifest.is_symlink() or not manifest.is_file():
            return False, f"path={manifest}:missing_or_not_file"
        if manifest.stat().st_size <= 0:
            return False, f"path={manifest}:empty_manifest"
        expected_sha = (record.manifest_sha256 or "").strip().lower()
        if not _SHA256_HEX_RE.fullmatch(expected_sha):
            return False, f"path={manifest}:invalid_recorded_sha256"
        actual_sha = compute_file_sha256(manifest)
        if actual_sha != expected_sha:
            return False, f"path={manifest}:sha256_mismatch"
        return True, None
    except (BackupChainError, OSError, ValueError) as exc:
        return False, f"path={manifest_hint}:{type(exc).__name__}:{exc}"


def record_has_valid_manifest(base_dir: Path, record: BackupRecord) -> bool:
    ok, _detail = check_record_manifest_status(base_dir, record)
    return ok


def read_manifest_system_identifier(manifest_path: Path) -> str | None:
    """Read top-level ``System-Identifier`` from a PostgreSQL 17/18 ``backup_manifest`` JSON file."""
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, Mapping):
        return None
    val = raw.get("System-Identifier")
    if val is None or isinstance(val, bool):
        return None
    text = str(val).strip()
    return text or None


def validate_backup_chain(
    records: Sequence[BackupRecord],
    target: BackupRecord,
    *,
    base_dir: Path | None = None,
    manifest_exists_fn: Callable[[BackupRecord], bool] | None = None,
) -> list[BackupRecord]:
    """Validate the complete chain ``[full, incr_1, ..., target]`` from root full to ``target``.

    Verifies every link has a safe backup ID, strictly boolean ``verified is True``, an intact
    ``backup_manifest`` on disk matching its recorded ``manifest_sha256``, continuous ``parent_id``
    links back to a ``full`` root, consistent ``chain_full_id``, and consistent
    ``system_identifier`` when recorded.
    """
    by_id = {r.backup_id: r for r in records}

    def _verify_manifest(rec: BackupRecord) -> None:
        if manifest_exists_fn is not None:
            if not bool(manifest_exists_fn(rec)):
                raise BackupChainError(f"备份节点缺少目录或 backup_manifest：{rec.backup_id!r}")
            return
        if base_dir is None:
            if not rec.manifest_path:
                raise BackupChainError(f"备份节点缺少 backup_manifest 路径：{rec.backup_id!r}")
            return
        try:
            bdir = record_backup_dir(base_dir, rec)
            if bdir.is_symlink() or not bdir.is_dir():
                raise BackupChainError(f"备份节点目录不存在或为符号链接：{rec.backup_id!r}")
            manifest = bdir / "backup_manifest"
            if manifest.is_symlink() or not manifest.is_file() or manifest.stat().st_size <= 0:
                raise BackupChainError(f"备份节点缺少有效的 backup_manifest：{rec.backup_id!r}")
        except OSError as exc:
            raise BackupChainError(
                f"无法访问备份节点 {rec.backup_id!r} 的目录或 backup_manifest：{exc}"
            ) from exc
        expected_sha = (rec.manifest_sha256 or "").strip().lower()
        if not _SHA256_HEX_RE.fullmatch(expected_sha):
            raise BackupChainError(
                f"备份节点缺少有效的 manifest_sha256 摘要记录：{rec.backup_id!r}"
            )
        try:
            actual_sha = compute_file_sha256(manifest)
        except OSError as exc:
            raise BackupChainError(f"无法读取备份节点 backup_manifest ({rec.backup_id!r})：{exc}") from exc
        if actual_sha != expected_sha:
            raise BackupChainError(
                f"备份节点 {rec.backup_id!r} 的 backup_manifest SHA-256 摘要不匹配"
                f"（记录 {expected_sha[:12]}...，实际 {actual_sha[:12]}...）"
            )

    chain: list[BackupRecord] = []
    seen: set[str] = set()
    cur: BackupRecord | None = target
    while cur is not None:
        validate_backup_id(cur.backup_id)
        if cur.backup_id in seen:
            raise BackupChainError(f"备份链存在循环引用：{cur.backup_id!r}")
        seen.add(cur.backup_id)
        if cur.verified is not True:
            raise BackupChainError(f"备份链包含未通过 pg_verifybackup 校验的节点：{cur.backup_id!r}")
        _verify_manifest(cur)
        chain.append(cur)
        if cur.kind == "full":
            if cur.parent_id is not None:
                raise BackupChainError(f"全量备份节点不应有父节点：{cur.backup_id!r}")
            break
        if not cur.parent_id:
            raise BackupChainError(f"增量备份节点缺少 parent_id：{cur.backup_id!r}")
        parent = by_id.get(cur.parent_id)
        if parent is None:
            raise BackupChainError(
                f"备份链断裂：{cur.backup_id!r} 依赖的父节点 {cur.parent_id!r} 不存在"
            )
        cur = parent

    chain.reverse()
    if not chain or chain[0].kind != "full":
        raise BackupChainError(f"备份链未以全量备份开头：{target.backup_id!r}")

    root_full = chain[0]
    expected_sysid = root_full.system_identifier
    for idx, node in enumerate(chain):
        if node.chain_full_id != root_full.backup_id:
            raise BackupChainError(
                f"备份链归属不一致：{node.backup_id!r} 的 chain_full_id={node.chain_full_id!r}，"
                f"预期为 {root_full.backup_id!r}"
            )
        if idx > 0 and node.parent_id != chain[idx - 1].backup_id:
            raise BackupChainError(
                f"备份链父子不连续：{node.backup_id!r} 的父节点为 {node.parent_id!r}，"
                f"预期为 {chain[idx - 1].backup_id!r}"
            )
        if expected_sysid and node.system_identifier and node.system_identifier != expected_sysid:
            raise BackupChainError(
                f"备份链集群 system_identifier 不一致：{node.backup_id!r} "
                f"({node.system_identifier}) != {root_full.backup_id!r} ({expected_sysid})"
            )
        if not expected_sysid and node.system_identifier:
            expected_sysid = node.system_identifier

    return chain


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
    - ``mode == "incremental"``: validates the ENTIRE dependency chain from the root full
      to the newest candidate parent; if broken or absent, raises :class:`BackupChainError`
      instructing to run ``--full`` next.
    - ``mode == "auto"``: looks for a verified full backup in the current ISO week and
      validates the complete dependency chain up to the latest verified member of that chain.
      If no weekly full exists or any link in the chain is missing/broken, falls back to a
      full backup.
    """
    eff_mode = (mode or "auto").strip().lower()
    if eff_mode not in ("auto", "full", "incremental"):
        raise ValueError(f"Unsupported backup mode: {mode!r} (expected auto|full|incremental)")

    if eff_mode == "full":
        return BackupDecision(kind="full", reason="forced_full")

    eff_tz = tz or dt.datetime.now().astimezone().tzinfo or dt.timezone.utc
    now_utc = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    cur_week = _iso_week_key(now_utc, eff_tz)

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

    if eff_mode == "incremental":
        if not verified_records:
            raise BackupChainError(
                "未找到已校验的父备份（backup_manifest 不存在）；请下一次改做全量（运行 --full）。"
            )
        latest_candidate = verified_records[-1]
        try:
            chain = validate_backup_chain(
                records,
                latest_candidate,
                base_dir=base_dir,
                manifest_exists_fn=manifest_exists_fn,
            )
        except BackupChainError as exc:
            raise BackupChainError(
                f"增量链完整性校验失败（{exc}）；请下一次改做全量（运行 --full）。"
            ) from exc
        parent = chain[-1]
        chain_sysid = next((n.system_identifier for n in chain if n.system_identifier), "")
        return BackupDecision(
            kind="incremental",
            reason="forced_incremental",
            parent=parent,
            chain_full_id=chain[0].backup_id,
            chain_system_identifier=chain_sysid,
        )

    # Auto mode: look for the newest verified full backup in the current ISO week.
    this_week_fulls = [
        r
        for r in verified_records
        if r.kind == "full"
        and _iso_week_key(parse_iso_utc(r.completed_at or r.created_at) or now_utc, eff_tz) == cur_week
    ]
    if not this_week_fulls:
        return BackupDecision(kind="full", reason="no_verified_full_this_week")

    active_full = this_week_fulls[-1]
    chain_members = [r for r in verified_records if r.chain_full_id == active_full.backup_id]
    if not chain_members:
        return BackupDecision(kind="full", reason="active_chain_missing_fallback_full")

    # Validate the latest head of the active week's chain all the way back to active_full.
    head = chain_members[-1]
    try:
        chain = validate_backup_chain(
            records,
            head,
            base_dir=base_dir,
            manifest_exists_fn=manifest_exists_fn,
        )
    except BackupChainError:
        return BackupDecision(kind="full", reason="chain_broken_fallback_full")

    chain_sysid = next((n.system_identifier for n in chain if n.system_identifier), "")
    return BackupDecision(
        kind="incremental",
        reason="weekly_full_present",
        parent=chain[-1],
        chain_full_id=chain[0].backup_id,
        chain_system_identifier=chain_sysid,
    )


def _compute_chain_depths(records: Sequence[BackupRecord]) -> dict[str, int]:
    """Compute distance from root full for each record (deeper children get larger numbers)."""
    by_id = {r.backup_id: r for r in records}
    depths: dict[str, int] = {}

    def _depth(bid: str, visiting: set[str]) -> int:
        if bid in depths:
            return depths[bid]
        rec = by_id.get(bid)
        if rec is None or rec.kind == "full" or not rec.parent_id or rec.parent_id in visiting:
            depths[bid] = 0
            return 0
        visiting.add(bid)
        d = 1 + _depth(rec.parent_id, visiting)
        visiting.discard(bid)
        depths[bid] = d
        return d

    for rec in records:
        _depth(rec.backup_id, set())
    return depths


def select_backups_to_prune(
    records: Sequence[BackupRecord],
    *,
    retain_full_count: int | None = None,
    retain_full_weeks: int | None = None,
    now: dt.datetime | None = None,
    protected_ids: Sequence[str] = (),
    unattributed_issues: Sequence[str] = (),
    base_dir: Path | None = None,
    manifest_valid_fn: Callable[[BackupRecord], bool] | None = None,
) -> PrunePlan:
    """Select ONLY explicitly expired, dependency-closed complete chains (child-first order).

    Retention contract:
    - Retain the newest ``retain_full_count`` **currently valid** full backups (default ``2``,
      approx. 2 weeks; ``retain_full_weeks`` is accepted as a backward-compatible count alias when
      ``retain_full_count`` is omitted).
    - A full backup counts toward the retention quota ONLY when ``verified is True``, it has a
      valid completion timestamp, AND (when ``base_dir`` or ``manifest_valid_fn`` is provided) its
      on-disk directory and ``backup_manifest`` currently exist with a matching SHA-256 digest.
      Damaged full backups do NOT consume a retention slot, are NOT automatically deleted, emit a
      warning, and never trigger deleting an older valid chain.
    - Every incremental backup is retained until its owning full backup is pruned.
    - When ANY incremental or unknown-kind backup has missing/corrupt metadata whose owning chain
      cannot be determined (``unattributed_issues`` non-empty), pruning pauses completely and emits
      warnings so no ancestor incremental or root full can ever be deleted.
    - When a corrupt/missing metadata record CAN be attributed to a chain (or any node in a chain is
      in ``protected_ids``), the entire chain (all parent incrementals and its root full) is kept
      with a warning.
    - A chain (owning full + all its incrementals) is pruned ONLY when:
      1. The owning full is currently valid, falls outside the newest ``retain_full_count``
         currently valid fulls, and is not in the protected chains/IDs;
      2. Every incremental referencing that ``chain_full_id`` has a valid completion timestamp,
         is unprotected, and traces cleanly via ``parent_id`` back to the owning full;
      3. No record outside that chain references any node in that chain via ``parent_id``.
    """
    _ = now  # retained in signature for backward compatibility
    raw_keep = (
        retain_full_count
        if retain_full_count is not None
        else (retain_full_weeks if retain_full_weeks is not None else DEFAULT_RETAIN_FULL_COUNT)
    )
    keep_fulls = max(1, int(raw_keep))
    protected_set = {str(x).strip() for x in protected_ids if x and str(x).strip()}
    unattributed_list = [str(x).strip() for x in unattributed_issues if x and str(x).strip()]

    by_id = {r.backup_id: r for r in records}
    full_records = [r for r in records if r.kind == "full"]
    full_records.sort(
        key=lambda r: (
            parse_iso_utc(r.completed_at or r.created_at) or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
            r.backup_id,
        )
    )

    if unattributed_list:
        pause_warnings = [f"prune_paused_unattributed_meta:{issue}" for issue in unattributed_list]
        return PrunePlan(
            prune_ids=(),
            keep_ids=tuple(sorted(r.backup_id for r in records)),
            pruned_full_ids=(),
            kept_full_ids=tuple(sorted(r.backup_id for r in full_records)),
            warnings=tuple(pause_warnings),
        )

    # Transitively expand protected_ids across parent_id links and owning full chains so that
    # corrupt/missing metadata on ANY child protects its parent incrementals and root full.
    protected_chains: set[str] = set()
    for pid in list(protected_set):
        rec = by_id.get(pid)
        if rec is not None:
            protected_chains.add(rec.chain_full_id)
            protected_set.add(rec.chain_full_id)
            seen_anc: set[str] = set()
            cur: BackupRecord | None = rec
            while cur is not None:
                if cur.backup_id in seen_anc:
                    break
                seen_anc.add(cur.backup_id)
                protected_set.add(cur.backup_id)
                protected_chains.add(cur.chain_full_id)
                protected_set.add(cur.chain_full_id)
                if cur.kind == "full" or not cur.parent_id:
                    break
                cur = by_id.get(cur.parent_id)
        else:
            protected_chains.add(pid)
            for r in records:
                if r.chain_full_id == pid or r.parent_id == pid:
                    protected_chains.add(r.chain_full_id)
                    protected_set.add(r.chain_full_id)

    # Guard against cross-chain parent references.
    for rec in records:
        if rec.kind != "full" and rec.parent_id:
            parent = by_id.get(rec.parent_id)
            if parent is not None and parent.chain_full_id != rec.chain_full_id:
                protected_chains.add(rec.chain_full_id)
                protected_chains.add(parent.chain_full_id)

    def _check_live_manifest(rec: BackupRecord) -> tuple[bool, str | None]:
        if manifest_valid_fn is not None:
            try:
                ok = bool(manifest_valid_fn(rec))
                return ok, (None if ok else f"path={rec.manifest_path or rec.backup_id}:manifest_check_failed")
            except (BackupChainError, OSError, ValueError) as exc:
                return False, f"path={rec.manifest_path or rec.backup_id}:{type(exc).__name__}:{exc}"
        if base_dir is not None:
            return check_record_manifest_status(base_dir, rec)
        return True, None

    # Only full backups whose directory & manifest are CURRENTLY valid count toward the retention quota.
    valid_fulls: list[BackupRecord] = []
    damaged_full_ids: set[str] = set()
    warnings: list[str] = []
    for rec in full_records:
        if rec.verified is not True:
            continue
        if parse_iso_utc(rec.completed_at or rec.created_at) is None:
            continue
        is_valid_manifest, detail = _check_live_manifest(rec)
        if not is_valid_manifest:
            damaged_full_ids.add(rec.backup_id)
            protected_chains.add(rec.backup_id)
            suffix = f":{detail}" if detail else ""
            warnings.append(f"prune_damaged_full_not_counted:{rec.backup_id}{suffix}")
            continue
        valid_fulls.append(rec)

    retained_valid_full_ids = {r.backup_id for r in valid_fulls[-keep_fulls:]}

    incrs_by_full: dict[str, list[BackupRecord]] = {}
    for rec in records:
        if rec.kind != "full":
            incrs_by_full.setdefault(rec.chain_full_id, []).append(rec)

    kept_full_ids: set[str] = set()
    pruned_full_ids: list[str] = []

    for rec in full_records:
        ts = parse_iso_utc(rec.completed_at or rec.created_at)
        if rec.backup_id in retained_valid_full_ids:
            kept_full_ids.add(rec.backup_id)
            continue
        if rec.backup_id in damaged_full_ids:
            kept_full_ids.add(rec.backup_id)
            continue
        if rec.verified is not True:
            kept_full_ids.add(rec.backup_id)
            warnings.append(f"prune_skipped_unverified_full:{rec.backup_id}")
            continue
        if rec.backup_id in protected_set or rec.backup_id in protected_chains:
            kept_full_ids.add(rec.backup_id)
            warnings.append(f"prune_skipped_protected_full:{rec.backup_id}")
            continue
        if ts is None:
            kept_full_ids.add(rec.backup_id)
            warnings.append(f"prune_skipped_unparseable_timestamp:{rec.backup_id}")
            continue

        # Owning full is explicitly expired (outside the newest keep_fulls currently valid fulls);
        # confirm every member of its chain is unprotected and traces cleanly back to this full.
        members = incrs_by_full.get(rec.backup_id, [])
        chain_closed = True
        for m in members:
            m_ts = parse_iso_utc(m.completed_at or m.created_at)
            if m.backup_id in protected_set:
                warnings.append(f"prune_skipped_protected_member:{rec.backup_id}:{m.backup_id}")
                chain_closed = False
                break
            if m_ts is None:
                warnings.append(f"prune_skipped_unparseable_member_ts:{rec.backup_id}:{m.backup_id}")
                chain_closed = False
                break
            seen: set[str] = set()
            cur: BackupRecord | None = m
            while cur is not None and cur.kind != "full":
                if cur.backup_id in seen or not cur.parent_id or cur.backup_id in protected_set:
                    chain_closed = False
                    break
                seen.add(cur.backup_id)
                parent = by_id.get(cur.parent_id)
                if parent is None or parent.chain_full_id != rec.backup_id:
                    chain_closed = False
                    break
                cur = parent
            if not chain_closed or cur is None or cur.backup_id != rec.backup_id:
                warnings.append(f"prune_skipped_unclosed_chain:{rec.backup_id}:{m.backup_id}")
                chain_closed = False
                break

        if chain_closed:
            pruned_full_ids.append(rec.backup_id)
        else:
            kept_full_ids.add(rec.backup_id)

    pruned_full_set = set(pruned_full_ids)
    depths = _compute_chain_depths(records)
    expired_incrs: list[BackupRecord] = []
    keep_ids: list[str] = []
    for rec in records:
        if rec.kind == "full":
            if rec.backup_id in kept_full_ids:
                keep_ids.append(rec.backup_id)
        else:
            if rec.chain_full_id in pruned_full_set:
                expired_incrs.append(rec)
            else:
                keep_ids.append(rec.backup_id)
                if rec.chain_full_id not in kept_full_ids:
                    warnings.append(
                        f"prune_kept_orphan_missing_full_meta:{rec.backup_id}:chain_full_id={rec.chain_full_id}"
                    )

    # Sort expired incrementals child-first (deepest depth first, then newest first).
    expired_incrs.sort(
        key=lambda r: (
            depths.get(r.backup_id, 0),
            parse_iso_utc(r.completed_at or r.created_at) or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
            r.backup_id,
        ),
        reverse=True,
    )
    prune_order = tuple([r.backup_id for r in expired_incrs] + pruned_full_ids)
    return PrunePlan(
        prune_ids=prune_order,
        keep_ids=tuple(sorted(keep_ids)),
        pruned_full_ids=tuple(pruned_full_ids),
        kept_full_ids=tuple(sorted(kept_full_ids)),
        warnings=tuple(warnings),
    )


def prune_expired_backups(
    base_dir: Path,
    *,
    retain_full_count: int | None = None,
    retain_full_weeks: int | None = None,
    now: dt.datetime | None = None,
    extra_protected_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """Apply :func:`select_backups_to_prune` on disk under ``base_dir`` (child-first, path-guarded)."""
    records, load_warnings, protected_ids, unattributed_issues = _scan_backup_metadata(base_dir)
    all_protected = set(protected_ids)
    all_protected.update(str(x).strip() for x in extra_protected_ids if x and str(x).strip())
    plan = select_backups_to_prune(
        records,
        retain_full_count=retain_full_count,
        retain_full_weeks=retain_full_weeks,
        now=now,
        protected_ids=sorted(all_protected),
        unattributed_issues=unattributed_issues,
        base_dir=base_dir,
    )
    all_warnings = list(load_warnings) + list(plan.warnings)
    for w in all_warnings:
        print(f"WARNING: retention prune: {w}", file=sys.stderr)

    by_id = {r.backup_id: r for r in records}
    removed: list[str] = []

    for bid in plan.prune_ids:
        rec = by_id.get(bid)
        if rec is None:
            continue
        bdir = safe_child_path(base_dir, rec.backup_id)
        meta_file = safe_child_path(base_dir / META_DIRNAME, f"{rec.backup_id}.json")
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
        "warnings": all_warnings,
    }


def resolve_restore_chain(
    records: Sequence[BackupRecord],
    *,
    base_dir: Path | None = None,
    target_id: str | None = None,
    manifest_exists_fn: Callable[[BackupRecord], bool] | None = None,
) -> list[BackupRecord]:
    """Resolve and validate the ordered ``[full, incr_1, ..., target]`` chain for ``pg_combinebackup``."""
    by_id = {r.backup_id: r for r in records}
    verified = [r for r in records if r.verified]
    verified.sort(
        key=lambda r: (
            parse_iso_utc(r.completed_at or r.created_at) or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
            r.backup_id,
        )
    )

    if target_id:
        clean_tid = validate_backup_id(target_id)
        target = by_id.get(clean_tid)
        if target is None:
            raise BackupChainError(f"未找到指定备份 ID：{clean_tid!r}")
    else:
        if not verified:
            raise BackupChainError("未找到校验通过的可用备份。")
        target = verified[-1]

    try:
        return validate_backup_chain(
            records,
            target,
            base_dir=base_dir,
            manifest_exists_fn=manifest_exists_fn,
        )
    except BackupChainError as exc:
        raise BackupChainError(
            f"恢复链完整性校验失败（{exc}）；请下一次改做全量（运行 --full）。"
        ) from exc


def estimate_next_backup_bytes(
    *,
    kind: str,
    records: Sequence[BackupRecord] = (),
    cluster_size_bytes: int | None = None,
) -> tuple[int, str]:
    """Estimate the size of the upcoming backup in bytes.

    - ``full``: latest verified full backup's size (fallback to ``cluster_size_bytes``).
    - ``incremental``: latest verified incremental backup's size (fallback to ``cluster_size_bytes``).
    """
    verified_same_kind = [
        r
        for r in records
        if r.verified is True and r.kind == kind and r.size_bytes > 0
    ]
    verified_same_kind.sort(
        key=lambda r: (
            parse_iso_utc(r.completed_at or r.created_at)
            or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
            r.backup_id,
        )
    )
    if verified_same_kind:
        ref = verified_same_kind[-1]
        return ref.size_bytes, f"last_{kind}:{ref.backup_id}"
    if cluster_size_bytes is not None and cluster_size_bytes > 0:
        return int(cluster_size_bytes), "cluster_size"
    return 0, "floor"


def compute_required_free_bytes(
    *,
    kind: str,
    records: Sequence[BackupRecord] = (),
    cluster_size_bytes: int | None = None,
    min_free_gb: float = 0.0,
) -> int:
    """Compute required free bytes = max(floor, ceil(estimated_backup_bytes * 1.2))."""
    floor = max(DEFAULT_MIN_FREE_BYTES_FLOOR, int(max(0.0, float(min_free_gb)) * 1024 * 1024 * 1024))
    est_bytes, _basis = estimate_next_backup_bytes(
        kind=kind,
        records=records,
        cluster_size_bytes=cluster_size_bytes,
    )
    if est_bytes <= 0:
        return floor
    dynamic_req = int(math.ceil(est_bytes * DEFAULT_BACKUP_FREE_MULTIPLIER))
    return max(floor, dynamic_req)


def describe_manual_deletable_chains(
    records: Sequence[BackupRecord] = (),
    *,
    base_dir: Path | None = None,
    active_full_id: str | None = None,
    protected_ids: Sequence[str] = (),
    unattributed_issues: Sequence[str] = (),
) -> tuple[list[str], bool]:
    """Identify chains safe for manual deletion using the EXACT same dependency and protection rules
    as :func:`select_backups_to_prune`.

    Returns ``(chain_descriptions, unsafe_or_ambiguous)``:
    - Re-scans ``base_dir`` via :func:`_scan_backup_metadata` when ``base_dir`` is provided so
      missing/corrupt metadata and unattributed incrementals apply the identical protection rules.
    - Evaluates ``select_backups_to_prune(..., retain_full_count=1, ...)`` while protecting
      ``active_full_id``, any corrupt/protected chains, and the newest currently valid full.
    - When unattributed metadata exists (``unattributed_issues`` non-empty), returns ``([], True)``
      so callers report that safe-to-delete chains cannot be determined instead of suggesting any
      chain an incremental might still depend on.
    """
    eff_records: Sequence[BackupRecord] = records
    eff_protected: set[str] = {str(x).strip() for x in protected_ids if x and str(x).strip()}
    eff_unattributed: list[str] = [str(x).strip() for x in unattributed_issues if x and str(x).strip()]
    scan_warnings: list[str] = []

    if base_dir is not None:
        scanned_records, scan_warnings, scanned_protected, scanned_unattributed = _scan_backup_metadata(base_dir)
        eff_records = scanned_records
        eff_protected.update(scanned_protected)
        eff_unattributed.extend(scanned_unattributed)

    if active_full_id:
        eff_protected.add(active_full_id)

    if eff_unattributed:
        return [], True

    plan = select_backups_to_prune(
        eff_records,
        retain_full_count=1,
        protected_ids=sorted(eff_protected),
        unattributed_issues=eff_unattributed,
        base_dir=base_dir,
    )
    if not plan.pruned_full_ids:
        has_protection_warning = bool(scan_warnings or plan.warnings)
        return [], has_protection_warning

    by_id = {r.backup_id: r for r in eff_records}
    by_chain: dict[str, list[BackupRecord]] = {}
    for rec in eff_records:
        by_chain.setdefault(rec.chain_full_id, []).append(rec)

    descriptions: list[str] = []
    for fid in plan.pruned_full_ids:
        frec = by_id.get(fid)
        if frec is None:
            continue
        members = by_chain.get(fid, [frec])
        total_bytes = sum(max(0, m.size_bytes) for m in members)
        descriptions.append(
            f"{frec.backup_id}（完成于 {frec.completed_at or frec.created_at or 'unknown'}，"
            f"共 {len(members)} 份，合计 {format_human_bytes(total_bytes)}）"
        )
    return descriptions, False


def compute_required_restore_free_bytes(chain_total_bytes: int) -> int:
    """Require at least ``chain_total_bytes * 1.2`` free bytes on the restore root filesystem."""
    return max(DEFAULT_MIN_FREE_BYTES_FLOOR, int(math.ceil(max(0, int(chain_total_bytes)) * DEFAULT_RESTORE_FREE_MULTIPLIER)))


def check_free_space(
    target_path: Path,
    *,
    required_bytes: int,
    disk_usage_fn: Callable[[Path], Any] = shutil.disk_usage,
    detail_suffix: str = "",
) -> tuple[int, int]:
    """Verify ``target_path``'s filesystem has at least ``required_bytes`` free."""
    probe = target_path
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    usage = disk_usage_fn(probe)
    free_bytes = int(getattr(usage, "free", 0))
    if free_bytes < required_bytes:
        extra = f"；{detail_suffix}" if detail_suffix else ""
        raise InsufficientSpaceError(
            f"目标路径 {target_path} 剩余空间不足："
            f"现有可用 {format_human_bytes(free_bytes)} ({free_bytes} bytes)，"
            f"本次需要 {format_human_bytes(required_bytes)} ({required_bytes} bytes){extra}"
        )
    return free_bytes, required_bytes


def _paths_overlap(a: Path, b: Path) -> bool:
    ra = a.resolve(strict=False)
    rb = b.resolve(strict=False)
    return ra == rb or rb in ra.parents or ra in rb.parents


def resolve_existing_device_id(
    path: Path,
    *,
    stat_fn: Callable[[Path], Any] = os.stat,
) -> int:
    """Return ``st_dev`` for ``path`` (or its nearest existing ancestor) without creating anything."""
    probe = path.expanduser()
    # Refuse any symlink component on the existing prefix so a path cannot silently jump filesystems.
    check = probe
    while not check.exists():
        if check.is_symlink():
            raise RestoreSafetyError(f"路径包含符号链接，拒绝继续：{check}")
        parent = check.parent
        if parent == check:
            break
        check = parent
    if check.is_symlink():
        raise RestoreSafetyError(f"路径为符号链接，拒绝继续：{check}")
    try:
        return int(stat_fn(check).st_dev)
    except OSError as exc:
        raise RestoreSafetyError(f"无法核验路径所在文件系统设备号（{path}）：{exc}") from exc


def validate_restore_targets(
    *,
    restore_root: Path,
    output_dir: Path,
    container_name: str,
    volume_name: str | None = None,
    base_dir: Path | None = None,
    forbidden_containers: Sequence[str] = (),
    forbidden_volumes: Sequence[str] = (),
    forbidden_mount_paths: Sequence[Path | str] = (),
    existing_containers: Sequence[str] = (),
) -> None:
    """Refuse any restore target that threatens production volumes, mounts, containers, or non-empty dirs.

    MUST be called before creating any directory, lock file, container, or volume.
    """
    clean_container = (container_name or "").strip()
    if not clean_container or not _SAFE_IDENT_RE.fullmatch(clean_container):
        raise RestoreSafetyError(f"非法的临时容器名称：{container_name!r}")

    blocked_containers = {c.strip().lower() for c in DEFAULT_FORBIDDEN_CONTAINER_NAMES}
    blocked_containers.update(c.strip().lower() for c in forbidden_containers if c and c.strip())
    if clean_container.lower() in blocked_containers:
        raise RestoreSafetyError(f"拒绝使用受保护的生产容器名称：{clean_container!r}")

    existing_c_set = {c.strip().lower() for c in existing_containers if c and c.strip()}
    if clean_container.lower() in existing_c_set:
        raise RestoreSafetyError(f"拒绝复用已存在的容器名称：{clean_container!r}")

    if volume_name is not None:
        clean_vol = volume_name.strip()
        if not clean_vol or not _SAFE_IDENT_RE.fullmatch(clean_vol):
            raise RestoreSafetyError(f"非法的临时卷名称：{volume_name!r}")
        blocked_vols = {v.strip().lower() for v in DEFAULT_FORBIDDEN_VOLUME_NAMES}
        blocked_vols.update(v.strip().lower() for v in forbidden_volumes if v and v.strip())
        low_vol = clean_vol.lower()
        if low_vol in blocked_vols or any(low_vol.endswith(sfx) for sfx in DEFAULT_FORBIDDEN_VOLUME_SUFFIXES):
            raise RestoreSafetyError(f"拒绝触碰受保护的生产数据卷：{clean_vol!r}")

    if restore_root.is_symlink():
        raise RestoreSafetyError(f"恢复根目录不得为符号链接：{restore_root}")
    if (restore_root / LOCK_FILENAME).is_symlink():
        raise RestoreSafetyError(f"锁文件必须为普通文件，拒绝符号链接：{restore_root / LOCK_FILENAME}")
    if output_dir.is_symlink():
        raise RestoreSafetyError(f"恢复目标目录不得为符号链接：{output_dir}")

    resolved_root = restore_root.resolve(strict=False)
    resolved_out = output_dir.resolve(strict=False)

    # output_dir MUST be a direct child of restore_root
    try:
        rel_out = resolved_out.relative_to(resolved_root)
    except ValueError as exc:
        raise RestoreSafetyError(
            f"恢复目标目录 {resolved_out} 必须位于隔离恢复根目录 {resolved_root} 下"
        ) from exc
    if len(rel_out.parts) != 1:
        raise RestoreSafetyError(
            f"恢复目标目录 {resolved_out} 必须为恢复根目录 {resolved_root} 下的直接唯一子目录"
        )

    for candidate in (resolved_root, resolved_out):
        if str(candidate) in DEFAULT_FORBIDDEN_PATHS:
            raise RestoreSafetyError(f"拒绝向受保护系统路径恢复：{candidate}")

    resolved_base: Path | None = None
    if base_dir is not None:
        if base_dir.is_symlink():
            raise RestoreSafetyError(f"备份根目录不得为符号链接：{base_dir}")
        resolved_base = base_dir.resolve(strict=False)
        if str(resolved_base) in DEFAULT_FORBIDDEN_PATHS:
            raise RestoreSafetyError(f"拒绝使用受保护系统路径作为备份根目录：{resolved_base}")
        if _paths_overlap(resolved_out, resolved_base) or _paths_overlap(resolved_root, resolved_base):
            raise RestoreSafetyError(
                f"恢复根目录/目标目录不得与备份归档目录 {resolved_base} 重叠：{resolved_root}"
            )

    for raw_mount in forbidden_mount_paths:
        raw_str = str(raw_mount or "").strip()
        if not raw_str:
            continue
        mp = Path(raw_str)
        if resolved_base is not None and _paths_overlap(resolved_base, mp):
            raise RestoreSafetyError(
                f"备份根目录与生产数据卷或生产容器挂载路径（{mp}）重叠，拒绝继续：{resolved_base}"
            )
        if _paths_overlap(resolved_root, mp) or _paths_overlap(resolved_out, mp):
            raise RestoreSafetyError(
                f"拒绝向生产数据卷或生产容器挂载路径（{mp}）及其子路径恢复：{resolved_out}"
            )

    if output_dir.exists():
        raise RestoreSafetyError(f"恢复目标子目录已存在，拒绝复用：{output_dir}")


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


def probe_docker_bind_mount_readonly(
    host_dir: Path,
    rel_existing_file: str,
    *,
    docker_image: str,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> bool:
    """Return True when ``docker run -v <host_dir>:/probe:ro`` sees ``rel_existing_file`` (zero writes)."""
    clean_rel = str(rel_existing_file or "").strip().lstrip("/")
    if not clean_rel or ".." in Path(clean_rel).parts:
        return False
    try:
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
                f"test -f {shlex.quote(f'/probe/{clean_rel}')}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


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
            f"无法检查 PostgreSQL 容器 {container_name!r}：{(res.stderr or '').strip()}"
        )
    return res.stdout.strip()


def list_existing_docker_containers(
    *,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[str]:
    """List all Docker container names; raises :class:`RestoreSafetyError` if enumeration fails."""
    c_res = run_fn(
        [docker_bin, "ps", "-a", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if c_res.returncode != 0:
        raise RestoreSafetyError(
            f"无法列举现有 Docker 容器，拒绝继续恢复：{(c_res.stderr or c_res.stdout or '').strip()}"
        )
    return [ln.strip() for ln in (c_res.stdout or "").splitlines() if ln.strip()]


def list_running_postgres_containers(
    *,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[str]:
    """List ALL running PostgreSQL containers on this Docker host (across all Compose projects & standalone)."""
    res = run_fn(
        [
            docker_bin,
            "ps",
            "--filter",
            "status=running",
            "--format",
            '{{.Names}}|{{.Image}}|{{.Label "com.docker.compose.service"}}',
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if res.returncode != 0:
        raise RestoreSafetyError(
            f"无法查询运行中的 PostgreSQL 容器，拒绝继续恢复：{(res.stderr or res.stdout or '').strip()}"
        )
    found: list[str] = []
    seen: set[str] = set()
    for raw_line in (res.stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("|", 2)
        cname = parts[0].strip()
        image = parts[1].strip().lower() if len(parts) >= 2 else ""
        service = parts[2].strip().lower() if len(parts) >= 3 else ""
        if not cname or cname in seen:
            continue
        is_pg = (
            service == "postgres"
            or "postgres" in image
            or cname.lower() in DEFAULT_FORBIDDEN_CONTAINER_NAMES
        )
        if is_pg:
            seen.add(cname)
            found.append(cname)
    return found


def list_compose_project_postgres_containers(
    compose_project: str,
    *,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[str]:
    """List all PostgreSQL containers (running or stopped) belonging to ``compose_project``."""
    proj = (compose_project or "").strip()
    if not proj:
        return []
    res = run_fn(
        [
            docker_bin,
            "ps",
            "-a",
            "--filter",
            f"label=com.docker.compose.project={proj}",
            "--filter",
            "label=com.docker.compose.service=postgres",
            "--format",
            "{{.Names}}",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if res.returncode != 0:
        raise RestoreSafetyError(
            f"无法查询 Compose 项目 {proj!r} 的 PostgreSQL 容器，拒绝继续恢复："
            f"{(res.stderr or res.stdout or '').strip()}"
        )
    return [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]


def list_compose_project_volumes(
    compose_project: str,
    *,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[str]:
    """List Docker volumes labeled with ``com.docker.compose.project=<compose_project>``."""
    proj = (compose_project or "").strip()
    if not proj:
        return []
    res = run_fn(
        [
            docker_bin,
            "volume",
            "ls",
            "--filter",
            f"label=com.docker.compose.project={proj}",
            "--format",
            "{{.Name}}",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if res.returncode != 0:
        raise RestoreSafetyError(
            f"无法查询 Compose 项目 {proj!r} 的数据卷，拒绝继续恢复："
            f"{(res.stderr or res.stdout or '').strip()}"
        )
    return [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]


_SAFE_RUN_TOKEN_RE = re.compile(r"^[0-9a-fA-F]{16,64}$")


def load_restore_run_record_by_token(restore_root: Path, run_token: str) -> dict[str, Any] | None:
    """Read-only on-demand lookup of ``restore_root/.runs/<run_token>.json`` (O_NOFOLLOW, regular file)."""
    tok = (run_token or "").strip()
    if not tok or not _SAFE_RUN_TOKEN_RE.fullmatch(tok):
        return None
    runs_dir = restore_root / RESTORE_RUNS_DIRNAME
    if runs_dir.is_symlink() or not runs_dir.is_dir():
        return None
    rec_path = runs_dir / f"{tok}.json"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(rec_path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            raw = json.load(fh)
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        return None
    if not isinstance(raw, dict):
        return None
    rec_tok = str(raw.get("run_token") or "").strip()
    cid = str(raw.get("container_id") or "").strip()
    cname = str(raw.get("container_name") or "").strip()
    cdir = str(raw.get("combined_dir") or "").strip()
    if rec_tok == tok and cid and cname and cdir:
        return raw
    return None


def load_restore_run_records(restore_root: Path) -> dict[str, dict[str, Any]]:
    """Read-only load of per-run restore records under ``restore_root/.runs/*.json``."""
    runs_dir = restore_root / RESTORE_RUNS_DIRNAME
    if runs_dir.is_symlink() or not runs_dir.is_dir():
        return {}
    records: dict[str, dict[str, Any]] = {}
    for path in sorted(runs_dir.glob("*.json")):
        rec = load_restore_run_record_by_token(restore_root, path.stem)
        if rec is not None:
            records[path.stem] = rec
    return records


def is_verified_tool_restore_container(
    container_name: str,
    *,
    restore_root: Path,
    run_records: Mapping[str, Mapping[str, Any]] | None = None,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> bool:
    """Return True iff ``container_name`` carries a restore-run label matching a persisted run record & full ID.

    Reads ``restore_root/.runs/<label_token>.json`` on demand by the container's live
    ``dalton.pg_restore_run`` Docker label (closing the concurrent-drill race window) and
    requires exact full container ID equality (no prefix matching), matching container name,
    and combined directory directly inside ``restore_root``.
    """
    res = run_fn(
        [
            docker_bin,
            "inspect",
            "-f",
            f'{{{{.Id}}}}|{{{{index .Config.Labels "{RESTORE_RUN_LABEL_KEY}"}}}}',
            container_name,
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if res.returncode != 0:
        return False
    raw_out = (res.stdout or "").strip()
    if "|" not in raw_out:
        return False
    actual_id, label_token = raw_out.split("|", 1)
    actual_id = actual_id.strip()
    label_token = label_token.strip()
    if not actual_id or not label_token:
        return False
    rec: Mapping[str, Any] | None = load_restore_run_record_by_token(restore_root, label_token)
    if rec is None and run_records is not None:
        candidate = run_records.get(label_token)
        if isinstance(candidate, Mapping):
            rec = candidate
    if not isinstance(rec, Mapping):
        return False
    rec_cname = str(rec.get("container_name") or "").strip()
    rec_cid = str(rec.get("container_id") or "").strip()
    rec_cdir = str(rec.get("combined_dir") or "").strip()
    if rec_cname != container_name or not rec_cid or not rec_cdir:
        return False
    # Exact full container ID comparison (never allow prefix/truncated ID matches).
    if actual_id != rec_cid:
        return False
    resolved_root = restore_root.resolve(strict=False)
    resolved_cdir = Path(rec_cdir).resolve(strict=False)
    return resolved_cdir.parent == resolved_root


def is_container_running(
    container_name: str,
    *,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> bool:
    """Return True iff ``container_name`` is currently running; raises :class:`RestoreSafetyError` on inspect failure."""
    res = run_fn(
        [docker_bin, "inspect", "-f", "{{.State.Running}}", container_name],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if res.returncode != 0:
        raise RestoreSafetyError(
            f"无法确认 PostgreSQL 容器 {container_name!r} 的运行状态，拒绝继续恢复："
            f"{(res.stderr or res.stdout or '').strip()}"
        )
    return (res.stdout or "").strip().lower() == "true"


def list_existing_docker_volumes(
    *,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[str]:
    """List existing Docker volume names; raises :class:`RestoreSafetyError` if enumeration fails."""
    v_res = run_fn(
        [docker_bin, "volume", "ls", "--format", "{{.Name}}"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if v_res.returncode != 0:
        raise RestoreSafetyError(
            f"无法列举现有 Docker 数据卷，拒绝继续恢复：{(v_res.stderr or v_res.stdout or '').strip()}"
        )
    return [ln.strip() for ln in (v_res.stdout or "").splitlines() if ln.strip()]


def inspect_container_mounts(
    container_name: str,
    *,
    strict: bool = False,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[list[str], list[str]]:
    """Return ``(volume_names, mount_source_paths)`` (covering both volume and bind mounts)."""
    res = run_fn(
        [
            docker_bin,
            "inspect",
            "-f",
            "{{range .Mounts}}{{.Type}}|{{.Name}}|{{.Source}}\n{{end}}",
            container_name,
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if res.returncode != 0:
        if strict:
            raise RestoreSafetyError(
                f"无法检查 PostgreSQL 容器 {container_name!r} 的挂载配置，拒绝继续恢复："
                f"{(res.stderr or res.stdout or '').strip()}"
            )
        return [], []
    vol_names: list[str] = []
    source_paths: list[str] = []
    for raw_line in (res.stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("|", 2)
        mtype = parts[0].strip() if len(parts) >= 1 else ""
        mname = parts[1].strip() if len(parts) >= 2 else ""
        msrc = parts[2].strip() if len(parts) >= 3 else ""
        if mtype == "volume" and mname:
            vol_names.append(mname)
        if msrc:
            source_paths.append(msrc)
    if strict and not source_paths:
        raise RestoreSafetyError(
            f"PostgreSQL 容器 {container_name!r} 返回空挂载列表，无法确认生产数据目录，拒绝继续恢复。"
        )
    return vol_names, source_paths


def inspect_volume_mountpoints(
    volume_names: Sequence[str],
    *,
    strict: bool = False,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[str]:
    """Return host mountpoint paths for named volumes; fails closed when ``strict=True``."""
    paths: list[str] = []
    for vol in volume_names:
        clean = str(vol or "").strip()
        if not clean:
            continue
        res = run_fn(
            [docker_bin, "volume", "inspect", "-f", "{{.Mountpoint}}", clean],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res.returncode == 0 and (res.stdout or "").strip():
            paths.append(res.stdout.strip())
        elif strict:
            raise RestoreSafetyError(
                f"无法核验受保护数据卷 {clean!r} 的挂载路径，拒绝继续恢复："
                f"{(res.stderr or res.stdout or 'empty mountpoint').strip()}"
            )
    return paths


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


def query_postgres_over_host_tcp(
    *,
    host_bin_dir: Path,
    pg_host: str,
    pg_port: int,
    pg_user: str,
    pg_db: str,
    pg_password: str,
    sql: str,
    timeout_s: int = 30,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    """Query PostgreSQL over host TCP via ``psql`` (used to confirm host mode hits the same cluster)."""
    psql_path = host_bin_dir / "psql"
    if not psql_path.is_file():
        which_psql = shutil.which("psql")
        if not which_psql:
            raise BackupError(f"宿主机模式需要 psql 核对目标集群 system_identifier，但未找到：{psql_path}")
        psql_path = Path(which_psql)
    env = dict(os.environ)
    env["PGPASSFILE"] = "/dev/null"
    if pg_password:
        env["PGPASSWORD"] = pg_password
    res = run_fn(
        [
            str(psql_path),
            "-h",
            pg_host,
            "-p",
            str(pg_port),
            "-U",
            pg_user,
            "-d",
            pg_db,
            "-X",
            "-v",
            "ON_ERROR_STOP=1",
            "-Atc",
            sql,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    if res.returncode != 0:
        raise BackupError(
            f"宿主机 TCP 核对 {pg_host}:{pg_port} 失败：{(res.stderr or res.stdout or '').strip()}"
        )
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
                "未找到宿主机 PostgreSQL 18 客户端工具（pg_basebackup / pg_verifybackup / pg_combinebackup）；"
                "请安装 postgresql@18 或传入 --pg-bin-dir。"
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
            f"Docker 无法挂载目录 {probe_dir}；请将该目录加入 Docker/Colima 挂载或安装宿主机 PostgreSQL 18 客户端。"
        )

    found = detect_host_pg_bin_dir(host_pg_bin_dir, run_fn=run_fn)
    if found is not None:
        return "host", found

    raise BackupError(
        f"Docker 无法挂载目录 {probe_dir} 且宿主机未检测到 PostgreSQL 18 客户端。"
        "请在宿主机安装 postgresql@18（例如 `brew install postgresql@18`）或挂载备份目录到 Docker/Colima。"
    )


def _tcp_port_open(host: str, port: int, timeout_s: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _host_uid_gid_spec() -> str:
    return f"{os.getuid()}:{os.getgid()}"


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
            "system_identifier": rec.system_identifier,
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
            "--user",
            _host_uid_gid_spec(),
            "--network",
            f"container:{pg_container}",
            "-v",
            f"{base_dir.resolve()}:/backups",
            "-e",
            "HOME=/tmp",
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
                f"宿主机 PostgreSQL 端口 {pg_host}:{pg_port} 无法连通，无法执行宿主机模式 pg_basebackup。"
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
            "--user",
            _host_uid_gid_spec(),
            "-e",
            "HOME=/tmp",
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


def _is_missing_wal_summary_error(detail: str) -> bool:
    """Return True when ``pg_basebackup --incremental`` failed due to missing/expired WAL summaries."""
    low = (detail or "").lower()
    return (
        "wal summar" in low
        or "missing summary" in low
        or "summary file" in low
        or "summarize_wal" in low
    )


def _build_space_detail_suffix(
    *,
    base_dir: Path,
    kind: str,
    records: Sequence[BackupRecord],
    cluster_size_bytes: int | None,
    active_full_id: str | None,
    pre_pruned_ids: Sequence[str],
) -> str:
    est_bytes, basis = estimate_next_backup_bytes(
        kind=kind,
        records=records,
        cluster_size_bytes=cluster_size_bytes,
    )
    parts: list[str] = [
        f"估算依据={basis}（预估大小 {format_human_bytes(est_bytes)} × {DEFAULT_BACKUP_FREE_MULTIPLIER:g}）"
    ]
    if pre_pruned_ids:
        parts.append(f"本次已先清理过期备份 {len(pre_pruned_ids)} 份（{', '.join(pre_pruned_ids)}）")
    else:
        parts.append("已执行过期清理（当前无已过期的完整旧链可自动删除）")
    manual_chains, ambiguous_or_protected = describe_manual_deletable_chains(
        records,
        base_dir=base_dir,
        active_full_id=active_full_id,
    )
    if manual_chains:
        parts.append("可手动删除的旧链：" + "；".join(manual_chains))
    elif ambiguous_or_protected:
        parts.append(f"无法确认可以安全删除的链，请检查 {base_dir}")
    else:
        parts.append("当前无额外可手动删除的旧链（仅剩最新基准链），请清理外置盘其他文件或扩容")
    return "；".join(parts)


def run_backup(
    *,
    base_dir: Path,
    pg_container: str,
    mode: str = "auto",
    tag: str = "scheduled",
    retain_full_count: int | None = None,
    retain_full_weeks: int | None = None,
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
    eff_retain_fulls = max(
        1,
        int(
            retain_full_count
            if retain_full_count is not None
            else (retain_full_weeks if retain_full_weeks is not None else DEFAULT_RETAIN_FULL_COUNT)
        ),
    )
    clean_tag = sanitize_tag(tag)
    base_dir = canonicalize_no_tilde_path(base_dir, label="备份根目录", error_cls=BackupError)
    base_dir.mkdir(parents=True, exist_ok=True)
    (base_dir / META_DIRNAME).mkdir(parents=True, exist_ok=True)
    staging_root = base_dir / STAGING_DIRNAME
    if staging_root.is_symlink():
        raise BackupError(f"暂存目录不得为符号链接：{staging_root}")
    staging_root.mkdir(parents=True, exist_ok=True)

    started_utc = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    backup_id = ""
    chosen_kind = ""
    stage_dir: Path | None = None

    with backup_base_lock(base_dir, exclusive=True):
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

            # Query summarize_wal, pg_version, cluster size, system_identifier, and external tablespaces (EXISTS).
            probe_sql = (
                "SELECT current_setting('summarize_wal') || '|' || "
                "current_setting('server_version_num') || '|' || "
                "COALESCE((SELECT sum(pg_database_size(oid)) FROM pg_database), 0) || '|' || "
                "(SELECT system_identifier::text FROM pg_control_system()) || '|' || "
                "(SELECT CASE WHEN EXISTS ("
                "  SELECT 1 FROM pg_tablespace WHERE spcname NOT IN ('pg_default', 'pg_global')"
                ") THEN 'true' ELSE 'false' END);"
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
            if len(parts) != 5 or parts[4].strip().lower() not in ("true", "false"):
                raise BackupError(
                    f"数据库前置探测输出不完整，无法确认 pg_tablespace 与集群标识：{probe_out!r}"
                )
            summarize_wal = parts[0].strip().lower()
            server_ver_num = int(parts[1].strip()) if parts[1].strip().isdigit() else 180000
            cluster_size_bytes = int(parts[2].strip()) if parts[2].strip().isdigit() else None
            server_sysid = parts[3].strip()
            has_external_tablespaces = parts[4].strip().lower() == "true"
            pg_major = str(server_ver_num // 10000)

            if has_external_tablespaces:
                ts_detail = ""
                try:
                    ts_json = query_postgres_in_container(
                        pg_container,
                        "SELECT COALESCE(json_agg(spcname ORDER BY spcname)::text, '[]') "
                        "FROM pg_tablespace WHERE spcname NOT IN ('pg_default', 'pg_global');",
                        pg_user=pg_user,
                        pg_db=pg_db,
                        pg_password=pg_password,
                        docker_bin=docker_bin,
                        run_fn=run_fn,
                    )
                    if ts_json:
                        ts_detail = f"（pg_tablespace: {ts_json}）"
                except Exception:
                    pass
                raise BackupError(
                    f"检测到不受支持的外置表空间{ts_detail}；"
                    "当前物理备份仅支持 pg_default 与 pg_global，请先迁移或清理外置表空间后再执行备份。"
                )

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

            # Verify target cluster system_identifier matches the chain's recorded system_identifier.
            if chosen_kind == "incremental" and decision.chain_system_identifier and server_sysid:
                if server_sysid != decision.chain_system_identifier:
                    raise BackupChainError(
                        f"目标库 system_identifier ({server_sysid}) 与增量链记录 "
                        f"({decision.chain_system_identifier}) 不一致，拒绝向不同集群追加增量；"
                        "请核对目标数据库或使用独立备份目录。"
                    )

            # Prune explicitly expired complete chains BEFORE checking free space so tight disks recover automatically.
            pre_prune_stats = prune_expired_backups(
                base_dir,
                retain_full_count=eff_retain_fulls,
                now=started_utc,
                extra_protected_ids=(decision.chain_full_id,) if decision.chain_full_id else (),
            )
            records = load_backup_records(base_dir)

            req_bytes = compute_required_free_bytes(
                kind=chosen_kind,
                records=records,
                cluster_size_bytes=cluster_size_bytes,
                min_free_gb=min_free_gb,
            )
            space_detail = _build_space_detail_suffix(
                base_dir=base_dir,
                kind=chosen_kind,
                records=records,
                cluster_size_bytes=cluster_size_bytes,
                active_full_id=decision.chain_full_id,
                pre_pruned_ids=pre_prune_stats["pruned_ids"],
            )
            # Check free space on the actual staging directory (and base_dir).
            check_free_space(
                staging_root,
                required_bytes=req_bytes,
                disk_usage_fn=disk_usage_fn,
                detail_suffix=space_detail,
            )
            check_free_space(
                base_dir,
                required_bytes=req_bytes,
                disk_usage_fn=disk_usage_fn,
                detail_suffix=space_detail,
            )

            eff_tool_mode, host_bin_dir = resolve_tool_mode(
                tool_mode,
                probe_dir=staging_root,
                docker_image=eff_image,
                host_pg_bin_dir=host_pg_bin_dir,
                docker_bin=docker_bin,
                run_fn=run_fn,
            )

            # In host mode, verify the TCP endpoint belongs to the exact same cluster as pg_container.
            if eff_tool_mode == "host" and server_sysid:
                assert host_bin_dir is not None
                tcp_sysid = query_postgres_over_host_tcp(
                    host_bin_dir=host_bin_dir,
                    pg_host=pg_host,
                    pg_port=pg_port,
                    pg_user=pg_user,
                    pg_db=pg_db,
                    pg_password=pg_password,
                    sql="SELECT system_identifier::text FROM pg_control_system();",
                    run_fn=run_fn,
                )
                if tcp_sysid != server_sysid:
                    raise BackupError(
                        f"宿主机端口 {pg_host}:{pg_port} 连接到的集群 system_identifier ({tcp_sysid}) "
                        f"与容器 {pg_container} ({server_sysid}) 不一致，已中止备份以防连错库。"
                    )

            stage_name = f"{backup_id}.tmp.{os.getpid()}.{secrets.token_hex(3)}"
            stage_rel = f"{STAGING_DIRNAME}/{stage_name}"
            stage_dir = base_dir / stage_rel
            parent_manifest_rel = (
                f"{decision.parent.backup_id}/backup_manifest"
                if decision.parent is not None
                else None
            )

            try:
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
            except BackupError as exc:
                if (
                    (mode or "auto").strip().lower() == "auto"
                    and chosen_kind == "incremental"
                    and _is_missing_wal_summary_error(str(exc))
                ):
                    print(
                        f"WARNING: incremental pg_basebackup failed due to missing WAL summaries ({exc}); "
                        "auto mode falling back to a full base backup.",
                        file=sys.stderr,
                    )
                    if stage_dir is not None and stage_dir.exists():
                        shutil.rmtree(stage_dir, ignore_errors=True)
                    chosen_kind = "full"
                    decision = BackupDecision(
                        kind="full",
                        reason="missing_wal_summary_fallback_full",
                    )
                    backup_id = make_backup_id("full", clean_tag, now=started_utc)
                    while (base_dir / backup_id).exists() or (
                        base_dir / META_DIRNAME / f"{backup_id}.json"
                    ).exists():
                        backup_id = f"{backup_id}-{secrets.token_hex(2)}"
                    full_req_bytes = compute_required_free_bytes(
                        kind="full",
                        records=records,
                        cluster_size_bytes=cluster_size_bytes,
                        min_free_gb=min_free_gb,
                    )
                    full_space_detail = _build_space_detail_suffix(
                        base_dir=base_dir,
                        kind="full",
                        records=records,
                        cluster_size_bytes=cluster_size_bytes,
                        active_full_id=None,
                        pre_pruned_ids=pre_prune_stats["pruned_ids"],
                    )
                    check_free_space(
                        staging_root,
                        required_bytes=full_req_bytes,
                        disk_usage_fn=disk_usage_fn,
                        detail_suffix=full_space_detail,
                    )
                    check_free_space(
                        base_dir,
                        required_bytes=full_req_bytes,
                        disk_usage_fn=disk_usage_fn,
                        detail_suffix=full_space_detail,
                    )
                    stage_name = f"{backup_id}.tmp.{os.getpid()}.{secrets.token_hex(3)}"
                    stage_rel = f"{STAGING_DIRNAME}/{stage_name}"
                    stage_dir = base_dir / stage_rel
                    _run_pg_basebackup(
                        tool_mode=eff_tool_mode,
                        host_bin_dir=host_bin_dir,
                        docker_bin=docker_bin,
                        docker_image=eff_image,
                        pg_container=pg_container,
                        base_dir=base_dir,
                        stage_rel_path=stage_rel,
                        parent_manifest_rel_path=None,
                        pg_host=pg_host,
                        pg_port=pg_port,
                        pg_user=pg_user,
                        pg_password=pg_password,
                        run_fn=run_fn,
                    )
                else:
                    raise

            # Confirm the resulting backup_manifest's System-Identifier matches the probed cluster.
            manifest_sysid = read_manifest_system_identifier(stage_dir / "backup_manifest")
            if manifest_sysid and server_sysid and manifest_sysid != server_sysid:
                raise BackupError(
                    f"备份产物 backup_manifest 中的 System-Identifier ({manifest_sysid}) "
                    f"与探测到的集群 ({server_sysid}) 不一致，拒绝发布。"
                )
            eff_sysid = manifest_sysid or server_sysid

            _run_pg_verifybackup(
                tool_mode=eff_tool_mode,
                host_bin_dir=host_bin_dir,
                docker_bin=docker_bin,
                docker_image=eff_image,
                mount_root=base_dir,
                rel_backup_path=stage_rel,
                run_fn=run_fn,
            )
            # An injected ``now`` (tests, replays) also stamps the record, so week-based decisions stay consistent.
            verified_at = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).isoformat(timespec="seconds")

            final_dir = safe_child_path(base_dir, backup_id)
            os.replace(stage_dir, final_dir)
            stage_dir = None

            manifest_file = final_dir / "backup_manifest"
            manifest_sha256 = compute_file_sha256(manifest_file)
            size_bytes = dir_size_bytes(final_dir)
            completed_at = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).isoformat(timespec="seconds")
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
                manifest_path=str(manifest_file.resolve()),
                pg_version=pg_major,
                tool_mode=eff_tool_mode,
                system_identifier=eff_sysid,
                manifest_sha256=manifest_sha256,
            )
            atomic_write_json(base_dir / META_DIRNAME / f"{backup_id}.json", record.to_dict())

            post_prune_stats = prune_expired_backups(
                base_dir,
                retain_full_count=eff_retain_fulls,
                now=dt.datetime.now(dt.timezone.utc),
            )
            combined_pruned = list(pre_prune_stats["pruned_ids"]) + list(post_prune_stats["pruned_ids"])
            combined_warnings = list(pre_prune_stats["warnings"]) + list(post_prune_stats["warnings"])
            prune_stats = {
                "pruned_ids": combined_pruned,
                "pre_pruned_ids": list(pre_prune_stats["pruned_ids"]),
                "post_pruned_ids": list(post_prune_stats["pruned_ids"]),
                "pruned_count": len(combined_pruned),
                "kept_count": post_prune_stats["kept_count"],
                "kept_full_ids": post_prune_stats["kept_full_ids"],
                "warnings": combined_warnings,
            }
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
    if tool_mode == "docker":
        out_parent = output_dir.parent.resolve()
        out_name = output_dir.name
        cmd = [
            docker_bin,
            "run",
            "--rm",
            "--user",
            _host_uid_gid_spec(),
            "-e",
            "HOME=/tmp",
            "-v",
            f"{base_dir.resolve()}:/backups:ro",
            "-v",
            f"{out_parent}:/restore_root",
            docker_image,
            "pg_combinebackup",
            *[f"/backups/{r.backup_id}" for r in chain],
            "-o",
            f"/restore_root/{out_name}",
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


def _wait_for_temp_postgres_ready(
    container_id: str,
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
            [docker_bin, "inspect", "-f", "{{.State.Running}}", container_id],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if inspect.returncode != 0 or inspect.stdout.strip() != "true":
            logs = run_fn(
                [docker_bin, "logs", "--tail", "40", container_id],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            raise BackupError(
                f"临时恢复容器 {container_id} 启动后退出："
                f"{(logs.stderr or logs.stdout or '').strip()}"
            )
        try:
            out = query_postgres_in_container(
                container_id,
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
        f"等待临时恢复容器 {container_id} 就绪超时（{timeout_s}s）：{last_err}"
    )


def collect_major_table_counts(
    container_id: str,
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
        container_id,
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
            container_id,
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


def build_docker_rm_dir_cmd(
    combined_dir: Path,
    *,
    docker_image: str,
    docker_bin: str = "docker",
) -> list[str]:
    """Build the scoped container-root command to remove a bind-mounted restore data directory.

    Reused by both automatic cleanup and the printed manual cleanup command so Linux deployments
    (where the PostgreSQL container changes ownership of the bind-mounted data directory to uid 999
    with mode 0700) clean up cleanly without requiring host sudo.
    """
    return [
        docker_bin,
        "run",
        "--rm",
        "--user",
        "0:0",
        "-v",
        f"{combined_dir.parent.resolve(strict=False)}:/restore_root",
        "--entrypoint",
        "rm",
        docker_image,
        "-rf",
        f"/restore_root/{combined_dir.name}",
    ]


def _cleanup_restore_resources(
    *,
    container_id: str | None,
    combined_dir: Path | None,
    docker_image: str,
    run_record_path: Path | None = None,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, dict[str, Any]]:
    """Remove only resources recorded for this restore run, handling each resource independently."""
    results: dict[str, dict[str, Any]] = {}

    if container_id:
        try:
            # Pass -v so any anonymous volume declared by the PG18 image is removed with the container.
            res = run_fn(
                [docker_bin, "rm", "-f", "-v", container_id],
                capture_output=True,
                text=True,
                check=False,
            )
            results["container"] = {
                "id": container_id,
                "removed": res.returncode == 0,
                "error": (
                    None
                    if res.returncode == 0
                    else (res.stderr or res.stdout or f"rc={res.returncode}").strip()
                ),
            }
        except Exception as exc:
            results["container"] = {
                "id": container_id,
                "removed": False,
                "error": str(exc),
            }

    if combined_dir is not None:
        err: str | None = None
        try:
            if combined_dir.exists():
                try:
                    shutil.rmtree(combined_dir)
                except OSError as exc:
                    # If postgres container changed ownership to uid 999 on Linux, remove via scoped root helper.
                    rm_res = run_fn(
                        build_docker_rm_dir_cmd(
                            combined_dir,
                            docker_image=docker_image,
                            docker_bin=docker_bin,
                        ),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if rm_res.returncode != 0:
                        err = f"host={exc}; docker={(rm_res.stderr or rm_res.stdout or '').strip()}"
            removed = not combined_dir.exists()
            if not removed and err is None:
                err = f"directory still exists after removal attempt: {combined_dir}"
        except Exception as exc:
            removed = False
            err = str(exc)
        results["combined_dir"] = {
            "path": str(combined_dir),
            "removed": removed,
            "error": None if removed else err,
        }

    # Remove per-run record only after all created resources of this run are cleanly removed.
    if run_record_path is not None and all(bool(v.get("removed")) for v in results.values()):
        try:
            run_record_path.unlink(missing_ok=True)
        except OSError:
            pass

    return results


def run_restore(
    *,
    base_dir: Path,
    restore_root: Path | None = None,
    target_id: str | None = None,
    container_name: str | None = None,
    docker_image: str = "dalton-postgres:18-pgvector",
    source_pg_container: str | None = None,
    compose_project: str | None = None,
    pg_user: str = "postgres",
    pg_db: str = "postgres",
    pg_password: str = "",
    ready_timeout_s: int = DEFAULT_READY_TIMEOUT_S,
    cleanup: bool = False,
    docker_bin: str = "docker",
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    disk_usage_fn: Callable[[Path], Any] = shutil.disk_usage,
    stat_fn: Callable[[Path], Any] = os.stat,
) -> dict[str, Any]:
    """Combine a full+incremental chain into an isolated unique directory and boot a temp container.

    Bind-mount only (never copies data into Docker volumes) and strict read-only preflight:
    - Rejects literal ``~`` paths and symlinks; canonicalizes ``base_dir`` and ``restore_root`` once.
    - Protects ALL running non-restore PostgreSQL containers on the host PLUS the current Compose
      project's PostgreSQL containers and volumes, while excluding temporary restore containers
      created by this tool (verified via both Docker label and ``restore_root/.runs/<token>.json``).
    - ZERO directories, lock files, bind probes, or containers are created until every safety,
      filesystem device-ID, chain integrity, and free-space check passes.
    """
    base_dir = canonicalize_no_tilde_path(base_dir, label="备份根目录", error_cls=RestoreSafetyError)
    eff_restore_root = canonicalize_no_tilde_path(
        restore_root if restore_root is not None else (base_dir.parent / "pg-restore"),
        label="隔离恢复根目录",
        error_cls=RestoreSafetyError,
    )

    # 1. Read-only base_dir & same-filesystem (st_dev) checks BEFORE touching anything on disk.
    if not base_dir.is_dir():
        raise RestoreSafetyError(f"备份根目录不存在或非目录：{base_dir}")
    base_dev = resolve_existing_device_id(base_dir, stat_fn=stat_fn)
    restore_dev = resolve_existing_device_id(eff_restore_root, stat_fn=stat_fn)
    if restore_dev != base_dev:
        raise RestoreSafetyError(
            f"恢复根目录 {eff_restore_root} (st_dev={restore_dev}) 与备份根目录 {base_dir} "
            f"(st_dev={base_dev}) 不在同一文件系统，拒绝继续恢复。"
        )

    # 2. Fail-closed protection scope: ALL running PostgreSQL containers on this host (excluding
    #    verified tool-created temporary restore containers) + current Compose project + source_pg_container.
    existing_containers = list_existing_docker_containers(docker_bin=docker_bin, run_fn=run_fn)
    existing_set = set(existing_containers)
    existing_volumes = set(list_existing_docker_volumes(docker_bin=docker_bin, run_fn=run_fn))

    all_running_pg = list_running_postgres_containers(docker_bin=docker_bin, run_fn=run_fn)
    clean_src = (source_pg_container or "").strip()
    protected_running_pg: list[str] = []
    for cname in all_running_pg:
        if cname != clean_src and is_verified_tool_restore_container(
            cname,
            restore_root=eff_restore_root,
            docker_bin=docker_bin,
            run_fn=run_fn,
        ):
            continue
        protected_running_pg.append(cname)

    compose_proj_containers = list_compose_project_postgres_containers(
        compose_project or "", docker_bin=docker_bin, run_fn=run_fn
    )
    compose_proj_volumes = list_compose_project_volumes(
        compose_project or "", docker_bin=docker_bin, run_fn=run_fn
    )

    forbidden_containers: list[str] = (
        list(DEFAULT_FORBIDDEN_CONTAINER_NAMES)
        + list(protected_running_pg)
        + list(compose_proj_containers)
    )
    live_pg_containers: list[str] = list(protected_running_pg)

    if clean_src:
        forbidden_containers.append(clean_src)
        if clean_src not in existing_set:
            raise RestoreSafetyError(
                f"找不到指定的源 PostgreSQL 容器 {clean_src!r}，无法核验生产挂载路径，拒绝继续恢复。"
            )
        if not is_container_running(clean_src, docker_bin=docker_bin, run_fn=run_fn):
            raise RestoreSafetyError(
                f"指定的源 PostgreSQL 容器 {clean_src!r} 未处于运行状态，无法核验生产挂载路径，拒绝继续恢复。"
            )
        if clean_src not in live_pg_containers:
            live_pg_containers.append(clean_src)

    for def_cname in sorted(DEFAULT_FORBIDDEN_CONTAINER_NAMES):
        if def_cname in existing_set and def_cname not in live_pg_containers:
            if is_container_running(def_cname, docker_bin=docker_bin, run_fn=run_fn):
                live_pg_containers.append(def_cname)

    if not live_pg_containers:
        raise RestoreSafetyError(
            "未找到正在运行的 PostgreSQL 容器，无法确认生产数据目录与卷挂载，拒绝继续恢复"
            "（请确认数据库正在运行或传入 --source-pg-container 指定）。"
        )

    containers_to_inspect = sorted(
        {c for c in forbidden_containers if c in existing_set} | set(live_pg_containers)
    )
    forbidden_volumes: list[str] = list(DEFAULT_FORBIDDEN_VOLUME_NAMES) + list(compose_proj_volumes)
    mounted_volumes: set[str] = set()
    forbidden_mount_paths: list[str] = []
    for cname in containers_to_inspect:
        c_vols, c_srcs = inspect_container_mounts(
            cname, strict=True, docker_bin=docker_bin, run_fn=run_fn
        )
        forbidden_volumes.extend(c_vols)
        mounted_volumes.update(c_vols)
        forbidden_mount_paths.extend(c_srcs)

    volumes_to_inspect = sorted(
        mounted_volumes | {v for v in forbidden_volumes if v in existing_volumes}
    )
    if volumes_to_inspect:
        forbidden_mount_paths.extend(
            inspect_volume_mountpoints(
                volumes_to_inspect, strict=True, docker_bin=docker_bin, run_fn=run_fn
            )
        )
    if not forbidden_mount_paths:
        raise RestoreSafetyError(
            "无法从正在运行的 PostgreSQL 容器或数据卷获取有效挂载路径，拒绝继续恢复。"
        )

    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%SZ")
    rand_id = secrets.token_hex(6)
    run_token = secrets.token_hex(16)
    eff_container = (container_name or "").strip() or f"dalton-pg-restore-{stamp.lower()}-{rand_id}"

    # 3. Read-only target validation BEFORE acquiring locks or creating any directory/lock file.
    pre_output = eff_restore_root / f"restore-preflight-{stamp}-{rand_id}"
    validate_restore_targets(
        restore_root=eff_restore_root,
        output_dir=pre_output,
        container_name=eff_container,
        base_dir=base_dir,
        forbidden_containers=forbidden_containers,
        forbidden_volumes=forbidden_volumes,
        forbidden_mount_paths=forbidden_mount_paths,
        existing_containers=existing_containers,
    )

    created_container_id: str | None = None
    created_combined_dir: Path | None = None
    run_record_path: Path | None = None
    succeeded = False

    try:
        # 4. Acquire read-only archive shared lock FIRST (zero writes on disk), then validate target chain
        #    and free space under the lock so concurrent pruning cannot invalidate the target between
        #    validation and restore-root creation.
        with archive_shared_lock(base_dir):
            records = load_backup_records(base_dir)
            chain = resolve_restore_chain(records, base_dir=base_dir, target_id=target_id)
            target = chain[-1]

            eff_output = eff_restore_root / f"restore-{target.backup_id}-{stamp}-{rand_id}"
            validate_restore_targets(
                restore_root=eff_restore_root,
                output_dir=eff_output,
                container_name=eff_container,
                base_dir=base_dir,
                forbidden_containers=forbidden_containers,
                forbidden_volumes=forbidden_volumes,
                forbidden_mount_paths=forbidden_mount_paths,
                existing_containers=existing_containers,
            )

            chain_total_bytes = sum(
                max(dir_size_bytes(record_backup_dir(base_dir, r)), r.size_bytes)
                for r in chain
            )
            req_restore_bytes = compute_required_restore_free_bytes(chain_total_bytes)
            check_free_space(eff_restore_root, required_bytes=req_restore_bytes, disk_usage_fn=disk_usage_fn)

            # Verify Docker can bind-mount base_dir read-only, then run full pg_verifybackup on
            # EVERY source backup in the chain under the archive shared lock BEFORE creating
            # restore_root or synthesizing with pg_combinebackup.
            can_bind_base = probe_docker_bind_mount_readonly(
                base_dir,
                f"{chain[0].backup_id}/backup_manifest",
                docker_image=docker_image,
                docker_bin=docker_bin,
                run_fn=run_fn,
            )
            if not can_bind_base:
                raise BackupError(
                    f"Docker 无法绑定挂载备份目录（{base_dir}）；"
                    "请先完成 Colima 外置盘挂载配置，或在可直接挂载该目录的另一台机器上执行恢复。"
                )

            for link in chain:
                try:
                    _run_pg_verifybackup(
                        tool_mode="docker",
                        host_bin_dir=None,
                        docker_bin=docker_bin,
                        docker_image=docker_image,
                        mount_root=base_dir,
                        rel_backup_path=link.backup_id,
                        run_fn=run_fn,
                    )
                except BackupError as exc:
                    raise BackupChainError(
                        f"源备份 {link.backup_id} 未通过 pg_verifybackup 完整校验（{exc}）；已停止恢复。"
                    ) from exc

            # 5. All read-only safety, archive-lock, full source verification, and space checks passed.
            #    Create isolated restore_root now, verify device ID again, and lock restore_root.
            eff_restore_root.mkdir(parents=True, exist_ok=True)
            if resolve_existing_device_id(eff_restore_root, stat_fn=stat_fn) != base_dev:
                raise RestoreSafetyError(
                    f"创建恢复根目录 {eff_restore_root} 后设备号与备份根目录 {base_dir} 不一致，拒绝继续恢复。"
                )

            with restore_root_lock(eff_restore_root):
                can_bind_out = probe_docker_bind_mount(
                    eff_restore_root,
                    docker_image=docker_image,
                    docker_bin=docker_bin,
                    run_fn=run_fn,
                )
                if not can_bind_out:
                    raise BackupError(
                        f"Docker 无法绑定挂载备份目录或恢复目录（{base_dir} / {eff_restore_root}）；"
                        "请先完成 Colima 外置盘挂载配置，或在可直接挂载该目录的另一台机器上执行恢复。"
                    )

                # Mark combined_dir before synthesis so failures during combine OR verify are always cleaned up.
                created_combined_dir = eff_output
                _run_pg_combinebackup(
                    tool_mode="docker",
                    host_bin_dir=None,
                    docker_bin=docker_bin,
                    docker_image=docker_image,
                    base_dir=base_dir,
                    chain=chain,
                    output_dir=eff_output,
                    run_fn=run_fn,
                )

                _run_pg_verifybackup(
                    tool_mode="docker",
                    host_bin_dir=None,
                    docker_bin=docker_bin,
                    docker_image=docker_image,
                    mount_root=eff_restore_root,
                    rel_backup_path=eff_output.name,
                    run_fn=run_fn,
                )

        # Shared lock released; combined_dir is verified and mounted directly via bind mount.
        mount_arg = f"{eff_output.resolve()}:/var/lib/postgresql/data"

        # Create first (captures exact container ID even if start fails), persist per-run record, then start.
        create_res = run_fn(
            [
                docker_bin,
                "create",
                "--name",
                eff_container,
                "--label",
                f"{RESTORE_RUN_LABEL_KEY}={run_token}",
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
        if create_res.returncode != 0 or not (create_res.stdout or "").strip():
            raise BackupError(
                f"创建临时 PostgreSQL 容器 {eff_container} 失败："
                f"{(create_res.stderr or create_res.stdout or '').strip()}"
            )
        created_container_id = create_res.stdout.strip().splitlines()[-1].strip()

        run_record_path = eff_restore_root / RESTORE_RUNS_DIRNAME / f"{run_token}.json"
        atomic_write_json(
            run_record_path,
            {
                "run_token": run_token,
                "container_id": created_container_id,
                "container_name": eff_container,
                "combined_dir": str(eff_output.resolve()),
                "restore_root": str(eff_restore_root.resolve()),
                "target_backup_id": target.backup_id,
                "created_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            },
        )

        start_res = run_fn(
            [docker_bin, "start", created_container_id],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if start_res.returncode != 0:
            raise BackupError(
                f"启动临时 PostgreSQL 容器 {eff_container} ({created_container_id}) 失败："
                f"{(start_res.stderr or start_res.stdout or '').strip()}"
            )

        _wait_for_temp_postgres_ready(
            created_container_id,
            pg_user=pg_user,
            pg_db=pg_db,
            pg_password=pg_password,
            timeout_s=ready_timeout_s,
            docker_bin=docker_bin,
            run_fn=run_fn,
        )
        table_counts = collect_major_table_counts(
            created_container_id,
            pg_user=pg_user,
            pg_db=pg_db,
            pg_password=pg_password,
            docker_bin=docker_bin,
            run_fn=run_fn,
        )
        succeeded = True

        cleanup_results: dict[str, dict[str, Any]] = {}
        cleaned_up = False
        if cleanup:
            cleanup_results = _cleanup_restore_resources(
                container_id=created_container_id,
                combined_dir=created_combined_dir,
                docker_image=docker_image,
                run_record_path=run_record_path,
                docker_bin=docker_bin,
                run_fn=run_fn,
            )
            cleaned_up = bool(cleanup_results) and all(
                bool(entry.get("removed")) for entry in cleanup_results.values()
            )

        return {
            "target_backup_id": target.backup_id,
            "chain": [r.backup_id for r in chain],
            "restore_root": str(eff_restore_root.resolve()),
            "combined_dir": str(eff_output.resolve()),
            "container_name": eff_container,
            "container_id": created_container_id,
            "docker_image": docker_image,
            "run_token": run_token,
            "run_record": str(run_record_path),
            "tool_mode": "docker",
            "cleanup_requested": bool(cleanup),
            "cleaned_up": cleaned_up,
            "cleanup_results": cleanup_results,
            "scope_note": RESTORE_SCOPE_NOTE,
            "tables": table_counts,
        }
    finally:
        if not succeeded:
            fail_cleanup = _cleanup_restore_resources(
                container_id=created_container_id,
                combined_dir=created_combined_dir,
                docker_image=docker_image,
                run_record_path=run_record_path,
                docker_bin=docker_bin,
                run_fn=run_fn,
            )
            residual = {k: v for k, v in fail_cleanup.items() if not v.get("removed")}
            if residual:
                print(
                    f"WARNING: restore failure cleanup left residual resources: "
                    f"{json.dumps(residual, ensure_ascii=False)}",
                    file=sys.stderr,
                )


# ---------------------------------------------------------------------------
# Formatting & .env helpers (used by shell entrypoints — no inline python -c)
# ---------------------------------------------------------------------------


def format_backup_summary_line(result: Mapping[str, Any], *, now: dt.datetime | None = None) -> str:
    """Format one ``backup.sh``-compatible terminal summary line."""
    ts = (now or dt.datetime.now().astimezone()).strftime("%Y-%m-%d %H:%M:%S")
    verified_str = "true" if bool(result.get("verified")) else "false"
    return (
        f"{ts} ok  {result['human_size']} {result['backup_path']} "
        f"id={result['backup_id']} kind={result['kind']} tag={result['tag']} verified={verified_str}"
    )


def format_restore_text_report(result: Mapping[str, Any]) -> str:
    """Format a human-readable restore drill report with exact cleanup results or manual commands."""
    lines = [
        f"Restore OK: target={result['target_backup_id']} chain={' -> '.join(result['chain'])}",
        f"Combined dir: {result['combined_dir']}",
        f"Temp container: {result['container_name']} (id={result.get('container_id') or ''}, cleaned_up={result['cleaned_up']})",
        f"Note: {result.get('scope_note') or RESTORE_SCOPE_NOTE}",
    ]
    tables = result.get("tables") or []
    lines.append(f"Major public tables ({len(tables)}):")
    for row in tables:
        lines.append(f"  {row['table']:<40} {row['row_count']}")
    if result.get("cleanup_requested"):
        lines.append("Cleanup verification:")
        for res_key, detail in (result.get("cleanup_results") or {}).items():
            status_lbl = "removed" if detail.get("removed") else f"FAILED ({detail.get('error')})"
            lines.append(f"  {res_key}: {status_lbl}")
    else:
        cname = str(result["container_name"])
        cid = str(result.get("container_id") or cname)
        combined_path = Path(str(result["combined_dir"]))
        docker_img = str(result.get("docker_image") or "dalton-postgres:18-pgvector")
        rm_dir_cmd = " ".join(
            shlex.quote(tok)
            for tok in build_docker_rm_dir_cmd(combined_path, docker_image=docker_img)
        )
        lines.append("")
        lines.append(f"Inspect: docker exec -it {shlex.quote(cname)} psql -U postgres -d postgres")
        rm_parts = [
            f"docker rm -f -v {shlex.quote(cid)}",
            rm_dir_cmd,
        ]
        if result.get("run_record"):
            rm_parts.append(f"rm -f -- {shlex.quote(str(result['run_record']))}")
        lines.append(f"Cleanup: {' && '.join(rm_parts)}")
    return "\n".join(lines)


def read_env_file_pg_fields(env_path: Path) -> dict[str, str]:
    """Read PostgreSQL connection & Compose project keys directly from a `.env` file."""
    wanted = {
        "COMPOSE_PROJECT_NAME",
        "DB_USER",
        "DB_PASSWORD",
        "DB_NAME",
        "PG_HOST_PORT",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_DB",
    }
    raw_map: dict[str, str] = {}
    if env_path.is_file() and not env_path.is_symlink():
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            m = _ENV_LINE_RE.match(raw_line)
            if not m:
                continue
            key, val = m.group(1), m.group(2).strip()
            if key not in wanted:
                continue
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            elif val:
                val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
            raw_map[key] = val
    return {
        "project_name": raw_map.get("COMPOSE_PROJECT_NAME", ""),
        "pg_user": raw_map.get("DB_USER") or raw_map.get("POSTGRES_USER") or "postgres",
        "pg_db": raw_map.get("DB_NAME") or raw_map.get("POSTGRES_DB") or "postgres",
        "pg_password": raw_map.get("DB_PASSWORD") or raw_map.get("POSTGRES_PASSWORD") or "",
        "pg_port": raw_map.get("PG_HOST_PORT") or "5432",
    }


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def _cmd_backup(args: argparse.Namespace) -> int:
    retain_count = (
        int(args.retain_fulls)
        if args.retain_fulls is not None
        else (int(args.retain_full_weeks) if args.retain_full_weeks is not None else DEFAULT_RETAIN_FULL_COUNT)
    )
    result = run_backup(
        base_dir=Path(args.base_dir),
        pg_container=args.pg_container,
        mode=args.mode,
        tag=args.tag,
        retain_full_count=retain_count,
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
    if args.output_format == "summary":
        print(format_backup_summary_line(result))
    else:
        print(json.dumps(result, ensure_ascii=False))
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    result = run_restore(
        base_dir=Path(args.base_dir),
        restore_root=Path(args.restore_root) if args.restore_root else None,
        target_id=args.target or None,
        container_name=args.container_name or None,
        docker_image=args.docker_image,
        source_pg_container=args.source_pg_container or None,
        compose_project=args.project_name or None,
        pg_user=args.pg_user,
        pg_db=args.pg_db,
        pg_password=os.environ.get("PGPASSWORD", ""),
        ready_timeout_s=int(args.ready_timeout),
        cleanup=bool(args.cleanup),
    )
    if args.output_format == "text":
        print(format_restore_text_report(result))
    else:
        print(json.dumps(result, ensure_ascii=False))
    if args.cleanup and not result.get("cleaned_up"):
        return 1
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    records = load_backup_records(Path(args.base_dir))
    print(json.dumps([r.to_dict() for r in records], ensure_ascii=False, indent=2))
    return 0


def _cmd_read_env_pg(args: argparse.Namespace) -> int:
    fields = read_env_file_pg_fields(Path(args.env_file))
    for key in ("project_name", "pg_user", "pg_db", "pg_password", "pg_port"):
        # Emit single-line value per key in fixed order (newlines stripped defensively).
        print(fields[key].replace("\n", "").replace("\r", ""))
    return 0


def _cmd_canonical_path(args: argparse.Namespace) -> int:
    resolved = canonicalize_no_tilde_path(args.path, label=args.label, error_cls=RestoreSafetyError)
    print(str(resolved))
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
    p_bak.add_argument("--retain-fulls", type=int, default=None)
    p_bak.add_argument("--retain-full-weeks", type=int, default=None)
    p_bak.add_argument("--min-free-gb", type=float, default=0.0)
    p_bak.add_argument("--tool-mode", default="auto", choices=("auto", "docker", "host"))
    p_bak.add_argument("--pg-bin-dir", default="")
    p_bak.add_argument("--pg-host", default="127.0.0.1")
    p_bak.add_argument("--pg-port", type=int, default=DEFAULT_PG_PORT)
    p_bak.add_argument("--pg-user", default="postgres")
    p_bak.add_argument("--pg-db", default="postgres")
    p_bak.add_argument("--docker-image", default="")
    p_bak.add_argument("--output-format", default="json", choices=("json", "summary"))
    p_bak.set_defaults(func=_cmd_backup)

    p_res = sub.add_parser("restore", help="Combine backups and boot a bind-mounted temporary restore container")
    p_res.add_argument("--base-dir", required=True)
    p_res.add_argument("--restore-root", default="")
    p_res.add_argument("--target", default="")
    p_res.add_argument("--container-name", default="")
    p_res.add_argument("--docker-image", default="dalton-postgres:18-pgvector")
    p_res.add_argument("--source-pg-container", default="")
    p_res.add_argument("--project-name", default="")
    p_res.add_argument("--pg-user", default="postgres")
    p_res.add_argument("--pg-db", default="postgres")
    p_res.add_argument("--ready-timeout", type=int, default=DEFAULT_READY_TIMEOUT_S)
    p_res.add_argument("--cleanup", action="store_true")
    p_res.add_argument("--output-format", default="json", choices=("json", "text"))
    p_res.set_defaults(func=_cmd_restore)

    p_ls = sub.add_parser("list", help="List recorded backups as JSON")
    p_ls.add_argument("--base-dir", required=True)
    p_ls.set_defaults(func=_cmd_list)

    p_env = sub.add_parser("read-env-pg", help="Read PG connection and project fields from .env")
    p_env.add_argument("--env-file", required=True)
    p_env.set_defaults(func=_cmd_read_env_pg)

    p_cp = sub.add_parser("canonical-path", help="Reject ~ and symlinks and print canonical absolute path")
    p_cp.add_argument("--path", required=True)
    p_cp.add_argument("--label", default="path")
    p_cp.set_defaults(func=_cmd_canonical_path)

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
