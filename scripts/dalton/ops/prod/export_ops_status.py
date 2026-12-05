#!/usr/bin/env python3
"""Everflow macOS host operational jobs status exporter (`var/dalton/ops_jobs_status.json`).

Pure Python 3 standard library only so macOS ``launchd`` (``com.dalton.ops-status-exporter``)
can run this script every 60 seconds without third-party dependencies.

Decouples ``src/dalton/autonomy/system_jobs.py`` from the host ``researchdata_bridge``
``GET /jobs/ops`` endpoint by atomically exporting operational job health to
``var/dalton/ops_jobs_status.json`` (bind-mounted into the backend container at
``/app/var/dalton/ops_jobs_status.json``).

Output JSON schema (``schema_version = 1``)::

    {
      "schema_version": 1,
      "generated_at": "2026-11-25T11:00:00+00:00",
      "host_platform": "macos",
      "exporter": "com.dalton.ops-status-exporter",
      "ttl_seconds": 300,
      "jobs": [
        {
          "key": "ops-db-backup",
          "kind": "ops_db_backup",
          "scope": "ops",
          "title": "数据库备份",
          "description": "宿主机 launchd 定时备份 PostgreSQL 数据库",
          "status": "on" | "off" | "partial" | "unknown",
          "last_run_at": "<ISO-8601 timestamp or null>",
          "last_result": "<sanitized status text or null>",
          "next_run_at": "<ISO-8601 timestamp or null>",
          "can_toggle": false,
          "can_run_now": false
        },
        ...
      ]
    }

Staleness contract:
- Default export cadence: every 60 seconds (``StartInterval = 60``).
- Default staleness threshold: ``300`` seconds (5 minutes; overridable via
  ``--ttl-seconds`` or ``DALTON_OPS_STATUS_MAX_AGE_SECONDS``).
- Backend readers MUST reject files older than the staleness threshold (or more
  than 60 seconds in the future) and report ``status = "unknown"``.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta, timezone
import fcntl
import http.client
import json
import logging
import math
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable
from zoneinfo import ZoneInfo

OPS_STATUS_SCHEMA_VERSION = 1
DEFAULT_OPS_STATUS_TTL_SECONDS = 300
EXPORTER_LABEL = "com.dalton.ops-status-exporter"
DEFAULT_REDIS_DIAG_STALE_SECONDS = 180
DEFAULT_REDIS_SERVER_SAMPLE_INTERVAL_SECONDS = 30
DEFAULT_REDIS_SERVER_STALE_SECONDS = DEFAULT_REDIS_SERVER_SAMPLE_INTERVAL_SECONDS * 3
DEFAULT_REDIS_ALERT_COOLDOWN_SECONDS = 1800
PG_BASEBACKUP_LABEL = "com.dalton.pg-basebackup"
DEFAULT_PG_BASEBACKUP_INCR_MAX_AGE_HOURS = 36.0
DEFAULT_PG_BASEBACKUP_FULL_MAX_AGE_HOURS = 8 * 24.0
DEFAULT_PG_BASEBACKUP_WEEKLY_FULL_EXEMPT_HOURS = 26.0
DEFAULT_PG_BASEBACKUP_WEEKLY_FULL_INCR_GRACE_HOURS = 62.0
DEFAULT_PG_BASEBACKUP_ALERT_COOLDOWN_SECONDS = 6 * 3600
DEFAULT_GATEWAY_URL = "http://127.0.0.1:8962"
DEFAULT_RESEARCH_HOST_HEALTH_URL = "http://127.0.0.1:8951/admin/health"
DEFAULT_LEGACY_BRIDGE_HEALTH_URL = "http://127.0.0.1:8960/healthz"
SHORT_OBS_SCHEMA_VERSION = 1
SHORT_OBS_MAX_GAP_SECONDS = 300.0
_RESEARCH_HOST_REQUIRED_COUNTER_FIELDS: tuple[str, ...] = (
    "connector_metrics",
    "ingest_metrics",
)
_LEGACY_BRIDGE_REQUIRED_COUNTER_FIELDS: tuple[str, ...] = (
    "route_metrics",
    "legacy_forwarded_calls_by_route",
    "legacy_forwarded_ingests_by_target",
)
PUBLIC_STDIO_SOURCE_IDS: tuple[str, ...] = ("dalton_sec", "dalton_macro")
DEFAULT_GATEWAY_ALERT_TIMEOUT_SECONDS = 30.0  # Matches Feishu DEFAULT_FEISHU_HTTP_TIMEOUT_MS (30s)
REDIS_DIAG_LARGE_PAYLOAD_BYTES = 512 * 1024
REDIS_DIAG_P2_RECOVERED_THRESHOLD = 5
REDIS_DIAG_P2_POOL_UTIL_THRESHOLD = 0.80
REDIS_DIAG_P2_LOOP_LAG_MS_THRESHOLD = 1500.0
REDIS_DIAG_P2_FORK_USEC_THRESHOLD = 200_000
REDIS_DIAG_P2_SLOWLOG_US_THRESHOLD = 100_000

_LOCAL_PATH_RE = re.compile(r"/(?:Users|private|opt|tmp|var)/[^\s,;:\"')\]>]+")

logger = logging.getLogger(__name__)


def _repo_root_default() -> Path:
    return Path(__file__).resolve().parents[4]


def _ensure_repo_root_on_sys_path() -> Path:
    """Ensure the repository root is on ``sys.path`` when invoked directly via LaunchAgent."""
    repo_root = _repo_root_default()
    repo_str = str(repo_root)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)
    return repo_root


_ensure_repo_root_on_sys_path()


def _import_public_stdio_metrics() -> Any:
    """Import ``src.dalton.public_stdio_metrics`` safely from direct script execution."""
    _ensure_repo_root_on_sys_path()
    from src.dalton import public_stdio_metrics

    return public_stdio_metrics


def _import_preflight() -> Any:
    """Import ``scripts.dalton.ops.prod.preflight`` safely from direct script execution."""
    _ensure_repo_root_on_sys_path()
    from scripts.dalton.ops.prod import preflight

    return preflight


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _scrub_local_paths(text: Any) -> str:
    """Replace host absolute paths starting with `/Users/`, `/private/`, `/opt/`, `/tmp/`, or `/var/` with `<local>`."""
    if text is None:
        return ""
    return _LOCAL_PATH_RE.sub("<local>", str(text)).strip()


def read_complete_tail_lines(
    path: Path,
    *,
    max_lines: int = 25,
    max_scan_bytes: int = 4 * 1024 * 1024,
) -> list[str]:
    """Read the last ``max_lines`` complete lines from ``path`` without truncating a line's leading prefix."""
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        file_size = fh.tell()
        if file_size <= 0:
            return []
        block_size = 65536
        pos = file_size
        blocks: list[bytes] = []
        newline_count = 0
        scanned = 0
        while pos > 0 and newline_count <= max_lines and scanned < max_scan_bytes:
            read_len = min(block_size, pos, max_scan_bytes - scanned)
            pos -= read_len
            fh.seek(pos, os.SEEK_SET)
            chunk = fh.read(read_len)
            blocks.append(chunk)
            newline_count += chunk.count(b"\n")
            scanned += read_len
        raw = b"".join(reversed(blocks))
        if pos > 0:
            first_nl = raw.find(b"\n")
            if first_nl == -1:
                return []
            raw = raw[first_nl + 1 :]
        decoded = raw.decode("utf-8", errors="replace").strip()
        if not decoded:
            return []
        return decoded.splitlines()[-max_lines:]


def probe_launchd_label_status(
    label: str,
    *,
    uid: int | None = None,
    launchctl_bin: str | None = None,
) -> str:
    """Return ``'on'`` if ``launchctl print gui/<uid>/<label>`` succeeds, ``'off'`` on non-zero exit, else ``'unknown'``."""
    try:
        uid_val = os.getuid() if uid is None else uid
        bin_path = launchctl_bin or os.environ.get("LAUNCHCTL_BIN", "").strip() or "/bin/launchctl"
        if not os.path.isabs(bin_path) and bin_path != "launchctl":
            bin_path = "launchctl"
        elif os.path.isabs(bin_path) and not os.path.exists(bin_path):
            bin_path = "launchctl"
        minimal_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
            "HOME": os.environ.get("HOME", os.path.expanduser("~")),
        }
        res = subprocess.run(
            [bin_path, "print", f"gui/{uid_val}/{label}"],
            env=minimal_env,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        return "on" if res.returncode == 0 else "off"
    except Exception:
        return "unknown"


def load_plist_dict(path: Path) -> dict[str, Any] | None:
    """Read a launchd plist file via ``plistlib`` and return its root dict, or ``None`` on error."""
    try:
        if not path.is_file():
            return None
        with path.open("rb") as fh:
            data = plistlib.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def resolve_host_tzinfo(
    localtime_path: Path = Path("/etc/localtime"),
    *,
    fallback_now: datetime | None = None,
) -> Any:
    """Resolve host IANA timezone from ``/etc/localtime`` symlink via ``ZoneInfo``."""
    for target_fn in (
        lambda: os.readlink(localtime_path),
        lambda: str(localtime_path.resolve()),
    ):
        try:
            raw_target = target_fn()
            marker = "zoneinfo/"
            idx = raw_target.find(marker)
            if idx != -1:
                iana_name = raw_target[idx + len(marker) :].strip("/")
                if iana_name:
                    return ZoneInfo(iana_name)
        except Exception:
            continue
    if fallback_now is not None and isinstance(fallback_now.tzinfo, ZoneInfo):
        return fallback_now.tzinfo
    return datetime.now().astimezone().tzinfo or timezone.utc


def compute_next_calendar_interval_iso(
    plist_data: dict[str, Any] | None,
    *,
    now: datetime | None = None,
    localtime_path: Path = Path("/etc/localtime"),
) -> str | None:
    """Compute next run ISO 8601 timestamp in host local timezone from ``StartCalendarInterval``."""
    if not isinstance(plist_data, dict):
        return None
    raw_interval = plist_data.get("StartCalendarInterval")
    intervals: list[dict[str, Any]] = []
    if isinstance(raw_interval, dict):
        intervals.append(raw_interval)
    elif isinstance(raw_interval, list):
        intervals.extend(x for x in raw_interval if isinstance(x, dict))
    if not intervals:
        return None

    for item in intervals:
        if any(k in item for k in ("Weekday", "Day", "Month")):
            return None

    tz = resolve_host_tzinfo(
        localtime_path=localtime_path,
        fallback_now=now,
    )
    now_local = (now or datetime.now(tz)).astimezone(tz)
    candidates: list[datetime] = []
    for item in intervals:
        raw_hour = item.get("Hour")
        raw_min = item.get("Minute", 0)
        if not isinstance(raw_hour, int) or isinstance(raw_hour, bool):
            continue
        if not isinstance(raw_min, int) or isinstance(raw_min, bool):
            continue
        if not (0 <= raw_hour <= 23 and 0 <= raw_min <= 59):
            continue
        cand = datetime(
            now_local.year,
            now_local.month,
            now_local.day,
            raw_hour,
            raw_min,
            0,
            tzinfo=tz,
        )
        if cand <= now_local:
            next_day = now_local.date() + timedelta(days=1)
            cand = datetime(
                next_day.year,
                next_day.month,
                next_day.day,
                raw_hour,
                raw_min,
                0,
                tzinfo=tz,
            )
        candidates.append(cand)
    if not candidates:
        return None
    return min(candidates).isoformat()


def inspect_pg_backup_job(
    *,
    pg_backup_log_file: Path,
    pg_backup_plist_file: Path,
    now: datetime | None = None,
    launchctl_bin: str | None = None,
    uid: int | None = None,
    localtime_path: Path = Path("/etc/localtime"),
) -> dict[str, Any]:
    """Inspect ``com.dalton.pg-backup`` launchd status, log file, and schedule."""
    job: dict[str, Any] = {
        "key": "ops-db-backup",
        "kind": "ops_db_backup",
        "scope": "ops",
        "title": "数据库备份",
        "description": "宿主机 launchd 定时备份 PostgreSQL 数据库",
        "status": "unknown",
        "last_run_at": None,
        "last_result": None,
        "next_run_at": None,
        "can_toggle": False,
        "can_run_now": False,
    }
    try:
        job["status"] = probe_launchd_label_status(
            "com.dalton.pg-backup",
            uid=uid,
            launchctl_bin=launchctl_bin,
        )
    except Exception:
        job["status"] = "unknown"

    try:
        if pg_backup_log_file.is_file():
            lines = read_complete_tail_lines(pg_backup_log_file, max_lines=25)
            non_empty = [ln.strip() for ln in lines if ln.strip()]
            if non_empty:
                last_line = non_empty[-1]
                parts = last_line.split()
                if len(parts) >= 3:
                    naive_dt = datetime.strptime(
                        f"{parts[0]} {parts[1]}",
                        "%Y-%m-%d %H:%M:%S",
                    )
                    job["last_run_at"] = naive_dt.astimezone().isoformat()
                    status_tok = parts[2].lower()
                    if status_tok == "ok":
                        size_tok = (
                            parts[3]
                            if len(parts) >= 4
                            and not parts[3].startswith(("/", "~"))
                            else ""
                        )
                        res_text = f"成功（{size_tok}）" if size_tok else "成功"
                    else:
                        res_text = "失败"
                    job["last_result"] = _scrub_local_paths(res_text)
    except Exception:
        pass

    try:
        plist_data = load_plist_dict(pg_backup_plist_file)
        job["next_run_at"] = compute_next_calendar_interval_iso(
            plist_data,
            now=now,
            localtime_path=localtime_path,
        )
    except Exception:
        pass

    return job


def _parse_pg_basebackup_ts(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _format_human_bytes_compact(num_bytes: int) -> str:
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


def _extract_plist_backup_dir_arg(pdata: Any) -> str:
    """Extract ``--backup-dir <dir>`` or ``--backup-dir=<dir>`` from launchd ``ProgramArguments``."""
    if not isinstance(pdata, dict):
        return ""
    prog_args = pdata.get("ProgramArguments")
    if not isinstance(prog_args, list):
        return ""
    found = ""
    i = 0
    while i < len(prog_args):
        tok = prog_args[i]
        if isinstance(tok, str):
            if tok == "--backup-dir" and i + 1 < len(prog_args) and isinstance(prog_args[i + 1], str):
                found = prog_args[i + 1].strip()
                i += 2
                continue
            if tok.startswith("--backup-dir="):
                found = tok.split("=", 1)[1].strip()
        i += 1
    return found


def resolve_pg_basebackup_dir(
    *,
    explicit_dir: Path | None = None,
    plist_file: Path | None = None,
    env: dict[str, str] | None = None,
) -> Path:
    """Resolve ``pg-base`` directory following the backup launchd job's actual configuration first.

    Precedence:
      1. Explicit caller argument (``explicit_dir`` / ``--pg-basebackup-dir``)
      2. ``--backup-dir`` in ``com.dalton.pg-basebackup.plist`` ``ProgramArguments``
      3. ``EnvironmentVariables.DALTON_PG_BASE_BACKUP_DIR`` in ``com.dalton.pg-basebackup.plist``
      4. ``${DALTON_BACKUP_ROOT}/pg-base`` from plist ``EnvironmentVariables``
      5. ``${DALTON_EXTERNAL_MOUNT_ROOT}/Dalton/backups/pg-base`` from plist ``EnvironmentVariables``
      6. Exporter environment fallback: ``DALTON_PG_BASE_BACKUP_DIR`` -> ``${DALTON_BACKUP_ROOT}/pg-base``
         -> ``${DALTON_EXTERNAL_MOUNT_ROOT}/Dalton/backups/pg-base`` (default ``/Volumes/EveSSD/Dalton/backups/pg-base``)
    """
    if explicit_dir is not None:
        return Path(explicit_dir).expanduser()

    plist_env: dict[str, Any] = {}
    plist_cli_dir = ""
    if plist_file is not None:
        pdata = load_plist_dict(plist_file)
        if isinstance(pdata, dict):
            plist_cli_dir = _extract_plist_backup_dir_arg(pdata)
            if isinstance(pdata.get("EnvironmentVariables"), dict):
                plist_env = pdata["EnvironmentVariables"]

    if plist_cli_dir:
        return Path(plist_cli_dir).expanduser()
    raw_plist_dir = str(plist_env.get("DALTON_PG_BASE_BACKUP_DIR") or "").strip()
    if raw_plist_dir:
        return Path(raw_plist_dir).expanduser()
    plist_backup_root = str(plist_env.get("DALTON_BACKUP_ROOT") or "").strip()
    if plist_backup_root:
        return Path(plist_backup_root).expanduser() / "pg-base"
    plist_ext_root = str(plist_env.get("DALTON_EXTERNAL_MOUNT_ROOT") or "").strip()
    if plist_ext_root:
        return Path(plist_ext_root).expanduser() / "Dalton" / "backups" / "pg-base"

    em = os.environ if env is None else env
    raw_env = (em.get("DALTON_PG_BASE_BACKUP_DIR") or "").strip()
    if raw_env:
        return Path(raw_env).expanduser()
    backup_root = (em.get("DALTON_BACKUP_ROOT") or "").strip()
    if backup_root:
        return Path(backup_root).expanduser() / "pg-base"
    ext_root = (em.get("DALTON_EXTERNAL_MOUNT_ROOT") or "").strip() or "/Volumes/EveSSD"
    return Path(ext_root).expanduser() / "Dalton" / "backups" / "pg-base"


def _is_pg_basebackup_lock_held(base_dir: Path) -> bool:
    """Return True iff ``base_dir/.pg-basebackup.lock`` exists as a regular file and is currently locked."""
    lock_path = base_dir / ".pg-basebackup.lock"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(lock_path), flags)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return False
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            return False
    finally:
        os.close(fd)


def _compact_basebackup_entry(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Validate one backup record field-by-field; never raises on malformed JSON values."""
    if raw is None:
        return None, None
    if not isinstance(raw, dict):
        return None, "record_not_object"
    raw_bid = raw.get("backup_id")
    if not isinstance(raw_bid, str) or not raw_bid.strip():
        return None, "missing_backup_id"
    bid = raw_bid.strip()

    raw_kind = raw.get("kind")
    kind = raw_kind.strip().lower() if isinstance(raw_kind, str) else ""
    if kind not in ("full", "incremental"):
        return None, f"invalid_kind:{bid}"

    raw_size = raw.get("size_bytes", 0)
    if isinstance(raw_size, bool) or (isinstance(raw_size, float) and not math.isfinite(raw_size)):
        return None, f"invalid_size_bytes:{bid}"
    try:
        size_bytes = int(raw_size if raw_size is not None else 0)
    except (TypeError, ValueError, OverflowError):
        return None, f"invalid_size_bytes:{bid}"
    if size_bytes < 0:
        return None, f"negative_size_bytes:{bid}"

    raw_completed = raw.get("completed_at") or raw.get("created_at")
    completed_ts = _parse_pg_basebackup_ts(raw_completed)
    if completed_ts is None:
        return None, f"invalid_completed_at:{bid}"
    completed_at = str(raw_completed).strip()

    raw_verified = raw.get("verified", False)
    if not isinstance(raw_verified, bool):
        return None, f"invalid_verified:{bid}"

    raw_human = raw.get("human_size")
    human_size = (
        raw_human.strip()
        if isinstance(raw_human, str) and raw_human.strip()
        else _format_human_bytes_compact(size_bytes)
    )
    raw_tag = raw.get("tag")
    tag = raw_tag.strip() if isinstance(raw_tag, str) and raw_tag.strip() else "scheduled"
    raw_ver_at = raw.get("verified_at")
    verified_at = raw_ver_at.strip() if isinstance(raw_ver_at, str) and raw_ver_at.strip() else None

    return (
        {
            "backup_id": bid,
            "kind": kind,
            "tag": tag,
            "completed_at": completed_at,
            "size_bytes": size_bytes,
            "human_size": human_size,
            "verified": raw_verified,
            "verified_at": verified_at,
        },
        None,
    )


def _iso_week_pair(ts: datetime, tz: Any) -> tuple[int, int]:
    iso = ts.astimezone(tz).isocalendar()
    return (int(iso.year), int(iso.week))


def _load_pg_basebackup_state(
    base_dir: Path,
    *,
    now: datetime | None = None,
    tz: Any = UTC,
) -> dict[str, Any]:
    """Read ``status.json`` and scan ``meta/*.json`` under ``base_dir``, isolating corrupt records."""
    summary: dict[str, Any] = {
        "initialized": False,
        "last_run_at": None,
        "last_run_ok": None,
        "last_error": None,
        "latest_full": None,
        "latest_incremental": None,
        "latest_verified": None,
        "verified_fulls_this_week": 0,
        "corrupt_records": [],
        "backup_in_progress": False,
    }
    if not base_dir.is_dir():
        return summary

    summary["backup_in_progress"] = _is_pg_basebackup_lock_held(base_dir)
    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    cur_week = _iso_week_pair(now_utc, tz)
    corrupt: list[str] = []

    status_path = base_dir / "status.json"
    if status_path.is_file():
        summary["initialized"] = True
        try:
            loaded = json.loads(status_path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                corrupt.append("status.json:not_object")
            else:
                raw_last_run = loaded.get("last_run_at")
                if isinstance(raw_last_run, str) and _parse_pg_basebackup_ts(raw_last_run) is not None:
                    summary["last_run_at"] = raw_last_run.strip()
                raw_ok = loaded.get("last_run_ok")
                if isinstance(raw_ok, bool):
                    summary["last_run_ok"] = raw_ok
                raw_err = loaded.get("last_error")
                if isinstance(raw_err, str) and raw_err.strip():
                    summary["last_error"] = raw_err.strip()
                expected_slot_kind = {
                    "latest_full": "full",
                    "latest_incremental": "incremental",
                    "latest_verified": None,
                }
                for field_name, req_kind in expected_slot_kind.items():
                    try:
                        entry, err_reason = _compact_basebackup_entry(loaded.get(field_name))
                    except Exception as exc:
                        corrupt.append(f"status.json:{field_name}:{type(exc).__name__}")
                        continue
                    if err_reason:
                        corrupt.append(f"status.json:{field_name}:{err_reason}")
                    elif entry is not None:
                        if req_kind is not None and entry.get("kind") != req_kind:
                            corrupt.append(
                                f"status.json:{field_name}:kind_mismatch:{entry.get('kind')}"
                            )
                        elif field_name == "latest_verified" and entry.get("verified") is not True:
                            corrupt.append(f"status.json:{field_name}:unverified_slot")
                        else:
                            summary[field_name] = entry
        except Exception as exc:
            corrupt.append(f"status.json:{type(exc).__name__}")

    meta_dir = base_dir / "meta"
    meta_entries: list[dict[str, Any]] = []
    if meta_dir.is_dir():
        for path in sorted(meta_dir.glob("*.json")):
            if not path.is_file() or path.is_symlink():
                continue
            summary["initialized"] = True
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                comp, err_reason = _compact_basebackup_entry(raw)
            except Exception as exc:
                corrupt.append(f"meta/{path.name}:{type(exc).__name__}")
                continue
            if err_reason or comp is None:
                corrupt.append(f"meta/{path.name}:{err_reason or 'invalid'}")
                continue
            meta_entries.append(comp)

    if meta_entries:
        meta_entries.sort(
            key=lambda e: (
                _parse_pg_basebackup_ts(e.get("completed_at")) or datetime.min.replace(tzinfo=UTC),
                str(e.get("backup_id") or ""),
            )
        )
        verified_entries = [e for e in meta_entries if e.get("verified") is True]
        fulls = [e for e in meta_entries if e.get("kind") == "full"]
        verified_fulls = [e for e in verified_entries if e.get("kind") == "full"]
        incrs = [e for e in meta_entries if e.get("kind") == "incremental"]
        verified_incrs = [e for e in verified_entries if e.get("kind") == "incremental"]

        # Authoritative meta/*.json records always take precedence over status.json slots.
        if verified_fulls or fulls:
            summary["latest_full"] = (verified_fulls or fulls)[-1]
        if verified_incrs or incrs:
            summary["latest_incremental"] = (verified_incrs or incrs)[-1]
        if verified_entries:
            summary["latest_verified"] = verified_entries[-1]
        if summary["last_run_at"] is None:
            summary["last_run_at"] = meta_entries[-1].get("completed_at")

        summary["verified_fulls_this_week"] = sum(
            1
            for e in verified_fulls
            if (ts := _parse_pg_basebackup_ts(e.get("completed_at"))) is not None
            and _iso_week_pair(ts, tz) == cur_week
        )
    elif isinstance(summary["latest_full"], dict) and summary["latest_full"].get("verified") is True:
        fts = _parse_pg_basebackup_ts(summary["latest_full"].get("completed_at"))
        if fts is not None and _iso_week_pair(fts, tz) == cur_week:
            summary["verified_fulls_this_week"] = 1

    if summary["latest_verified"] is None:
        cands = [
            e
            for e in (summary["latest_full"], summary["latest_incremental"])
            if isinstance(e, dict) and e.get("verified") is True
        ]
        if cands:
            cands.sort(
                key=lambda e: (
                    _parse_pg_basebackup_ts(e.get("completed_at")) or datetime.min.replace(tzinfo=UTC),
                    str(e.get("backup_id") or ""),
                )
            )
            summary["latest_verified"] = cands[-1]

    summary["corrupt_records"] = corrupt
    return summary


def evaluate_pg_basebackup_staleness(
    *,
    latest_full: dict[str, Any] | None,
    latest_incremental: dict[str, Any] | None,
    latest_verified: dict[str, Any] | None = None,
    verified_fulls_this_week: int | None = None,
    backup_in_progress: bool = False,
    enabled: bool = True,
    now: datetime | None = None,
    tz: Any = UTC,
    incr_max_age_hours: float = DEFAULT_PG_BASEBACKUP_INCR_MAX_AGE_HOURS,
    full_max_age_hours: float = DEFAULT_PG_BASEBACKUP_FULL_MAX_AGE_HOURS,
    weekly_full_exempt_hours: float = DEFAULT_PG_BASEBACKUP_WEEKLY_FULL_EXEMPT_HOURS,
    weekly_full_incr_grace_hours: float = DEFAULT_PG_BASEBACKUP_WEEKLY_FULL_INCR_GRACE_HOURS,
) -> list[dict[str, Any]]:
    """Evaluate staleness rules (>36h without verified incremental or >8d without verified full).

    Incremental timing rule:
    - Always timed strictly against ``latest_incremental`` (threshold: 36 hours).
    - **Weekly full-day exemption**: ONLY when the current ISO week has **exactly 1** verified
      full backup completed within the last 26 hours (``weekly_full_exempt_hours``, covering the
      next day's scheduled incremental completion window) AND any prior verified incremental is
      within 62 hours (``weekly_full_incr_grace_hours``, or no incremental exists yet during
      initial week-1 bootstrap). Repeated full backups in the same week
      (``verified_fulls_this_week >= 2``) never suppress ``incremental_overdue``.
    - **In-progress lock exemption**: While ``.pg-basebackup.lock`` is actively held by a running
      backup (``backup_in_progress=True``), ``incremental_overdue`` is suppressed to avoid
      mid-run false alerts.
    """
    _ = latest_verified  # Retained in signature for backward compatibility; timing uses latest_full & latest_incremental.
    if not enabled:
        return []
    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    cur_week = _iso_week_pair(now_utc, tz)
    issues: list[dict[str, Any]] = []

    full_ok = (
        isinstance(latest_full, dict)
        and latest_full.get("kind") == "full"
        and latest_full.get("verified") is True
    )
    full_ts = _parse_pg_basebackup_ts(latest_full.get("completed_at")) if full_ok else None
    full_age_h: float | None = None
    if not full_ok or full_ts is None:
        issues.append(
            {
                "reason": "full_overdue",
                "detail": f"超过 {int(round(full_max_age_hours / 24))} 天无校验通过的全量物理备份（尚未发现有效全量）",
            }
        )
    else:
        full_age_h = (now_utc - full_ts).total_seconds() / 3600.0
        if full_age_h > float(full_max_age_hours):
            issues.append(
                {
                    "reason": "full_overdue",
                    "detail": (
                        f"距最近校验通过的全量物理备份已过 {full_age_h / 24.0:.1f} 天"
                        f"（阈值 {full_max_age_hours / 24.0:.0f} 天）"
                    ),
                }
            )

    incr_ok = (
        isinstance(latest_incremental, dict)
        and latest_incremental.get("kind") == "incremental"
        and latest_incremental.get("verified") is True
    )
    incr_ts = _parse_pg_basebackup_ts(latest_incremental.get("completed_at")) if incr_ok else None
    incr_age_h = ((now_utc - incr_ts).total_seconds() / 3600.0) if incr_ts is not None else None

    eff_week_fulls = (
        int(verified_fulls_this_week)
        if verified_fulls_this_week is not None
        else (1 if (full_ts is not None and _iso_week_pair(full_ts, tz) == cur_week) else 0)
    )
    weekly_full_day_exempt = bool(
        full_ok
        and full_ts is not None
        and full_age_h is not None
        and _iso_week_pair(full_ts, tz) == cur_week
        and eff_week_fulls == 1
        and 0.0 <= full_age_h <= float(weekly_full_exempt_hours)
        and (incr_age_h is None or incr_age_h <= float(weekly_full_incr_grace_hours))
    )

    if not weekly_full_day_exempt and not backup_in_progress:
        if not incr_ok or incr_age_h is None:
            issues.append(
                {
                    "reason": "incremental_overdue",
                    "detail": f"超过 {incr_max_age_hours:.0f} 小时无校验通过的增量物理备份（尚未发现有效增量）",
                }
            )
        elif incr_age_h > float(incr_max_age_hours):
            issues.append(
                {
                    "reason": "incremental_overdue",
                    "detail": (
                        f"距最近校验通过的增量物理备份已过 {incr_age_h:.1f} 小时"
                        f"（阈值 {incr_max_age_hours:.0f} 小时）"
                    ),
                }
            )

    return issues


def _format_basebackup_part(label: str, entry: dict[str, Any] | None, tz: Any) -> str:
    if not isinstance(entry, dict):
        return f"{label}：暂无"
    ts = _parse_pg_basebackup_ts(entry.get("completed_at"))
    ts_str = ts.astimezone(tz).strftime("%m-%d %H:%M") if ts is not None else "未知时间"
    size_str = str(entry.get("human_size") or "0B")
    ver_str = "校验通过" if entry.get("verified") is True else "未通过校验"
    return f"{label} {ts_str}（{size_str}，{ver_str}）"


def inspect_pg_basebackup_job(
    *,
    pg_basebackup_dir: Path | None,
    pg_basebackup_plist_file: Path,
    now: datetime | None = None,
    launchctl_bin: str | None = None,
    uid: int | None = None,
    localtime_path: Path = Path("/etc/localtime"),
    incr_max_age_hours: float = DEFAULT_PG_BASEBACKUP_INCR_MAX_AGE_HOURS,
    full_max_age_hours: float = DEFAULT_PG_BASEBACKUP_FULL_MAX_AGE_HOURS,
) -> dict[str, Any]:
    """Inspect ``com.dalton.pg-basebackup`` launchd status, latest full/incremental backups, and staleness."""
    job: dict[str, Any] = {
        "key": "ops-pg-basebackup",
        "kind": "ops_pg_basebackup",
        "scope": "ops",
        "title": "数据库增量物理备份",
        "description": "宿主机 launchd 每日增量 / 每周全量 PostgreSQL 物理备份",
        "status": "unknown",
        "last_run_at": None,
        "last_result": None,
        "next_run_at": None,
        "can_toggle": False,
        "can_run_now": False,
        "latest_full": None,
        "latest_incremental": None,
        "latest_verified": None,
        "verified_fulls_this_week": 0,
        "stale_reasons": [],
        "corrupt_records": [],
        "last_run_ok": None,
    }
    try:
        job["status"] = probe_launchd_label_status(
            PG_BASEBACKUP_LABEL,
            uid=uid,
            launchctl_bin=launchctl_bin,
        )
    except Exception:
        job["status"] = "unknown"

    try:
        plist_data = load_plist_dict(pg_basebackup_plist_file)
        job["next_run_at"] = compute_next_calendar_interval_iso(
            plist_data,
            now=now,
            localtime_path=localtime_path,
        )
    except Exception:
        pass

    tz = resolve_host_tzinfo(localtime_path=localtime_path, fallback_now=now)
    eff_dir = resolve_pg_basebackup_dir(
        explicit_dir=pg_basebackup_dir,
        plist_file=pg_basebackup_plist_file,
    )
    try:
        state = _load_pg_basebackup_state(eff_dir, now=now, tz=tz)
    except Exception as exc:
        job["status"] = "partial" if job["status"] == "on" else "unknown"
        job["last_result"] = _scrub_local_paths(f"状态读取异常：{type(exc).__name__}")
        job["corrupt_records"] = [f"load_error:{type(exc).__name__}"]
        return job

    job["latest_full"] = state["latest_full"]
    job["latest_incremental"] = state["latest_incremental"]
    job["latest_verified"] = state["latest_verified"]
    job["verified_fulls_this_week"] = state["verified_fulls_this_week"]
    job["corrupt_records"] = state["corrupt_records"]
    job["last_run_at"] = state["last_run_at"]
    job["last_run_ok"] = state["last_run_ok"]
    job["backup_in_progress"] = bool(state.get("backup_in_progress"))

    enabled = job["status"] == "on" or bool(state["initialized"])
    issues = evaluate_pg_basebackup_staleness(
        latest_full=state["latest_full"],
        latest_incremental=state["latest_incremental"],
        latest_verified=state["latest_verified"],
        verified_fulls_this_week=state["verified_fulls_this_week"],
        backup_in_progress=bool(state.get("backup_in_progress")),
        enabled=enabled,
        now=now,
        tz=tz,
        incr_max_age_hours=incr_max_age_hours,
        full_max_age_hours=full_max_age_hours,
    )
    job["stale_reasons"] = [i["reason"] for i in issues]

    if enabled:
        parts = [
            _format_basebackup_part("全量", state["latest_full"], tz),
            _format_basebackup_part("增量", state["latest_incremental"], tz),
        ]
        if state["last_run_ok"] is False:
            parts.append("最近一次运行失败")
        if state["corrupt_records"]:
            parts.append(f"忽略损坏元数据 {len(state['corrupt_records'])} 条")
        if issues:
            parts.append("超期：" + "；".join(i["detail"] for i in issues))
            if job["status"] == "on":
                job["status"] = "partial"
        elif (state["last_run_ok"] is False or state["corrupt_records"]) and job["status"] == "on":
            job["status"] = "partial"
        job["last_result"] = _scrub_local_paths("；".join(parts))

    return job


def evaluate_pg_basebackup_alerts(
    job: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
    now: datetime | None = None,
    tz: Any = UTC,
    incr_max_age_hours: float = DEFAULT_PG_BASEBACKUP_INCR_MAX_AGE_HOURS,
    full_max_age_hours: float = DEFAULT_PG_BASEBACKUP_FULL_MAX_AGE_HOURS,
    cooldown_seconds: int = DEFAULT_PG_BASEBACKUP_ALERT_COOLDOWN_SECONDS,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Evaluate deduplicated overdue alerts for PostgreSQL incremental physical backups."""
    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    now_ts = now_utc.timestamp()
    cur_state = dict(state or {})
    next_state = dict(cur_state)

    enabled = bool(
        job.get("status") in ("on", "partial")
        or job.get("latest_full") is not None
        or job.get("latest_incremental") is not None
        or job.get("last_run_at") is not None
    )
    issues = evaluate_pg_basebackup_staleness(
        latest_full=job.get("latest_full"),
        latest_incremental=job.get("latest_incremental"),
        latest_verified=job.get("latest_verified"),
        verified_fulls_this_week=job.get("verified_fulls_this_week"),
        backup_in_progress=bool(job.get("backup_in_progress")),
        enabled=enabled,
        now=now_utc,
        tz=tz,
        incr_max_age_hours=incr_max_age_hours,
        full_max_age_hours=full_max_age_hours,
    )
    if not issues:
        next_state["active_reasons"] = []
        next_state["last_sent_ts"] = 0.0
        return [], next_state

    reason_keys = sorted(i["reason"] for i in issues)
    prev_reasons = sorted(str(x) for x in (cur_state.get("active_reasons") or []))
    prev_ts = float(cur_state.get("last_sent_ts", 0.0) or 0.0)
    cooldown_elapsed = (not prev_ts) or ((now_ts - prev_ts) >= max(0, int(cooldown_seconds)))
    has_new_reason = any(r not in prev_reasons for r in reason_keys)

    if not (cooldown_elapsed or has_new_reason):
        return [], next_state

    detail = _scrub_local_paths("PostgreSQL 增量物理备份告警：" + "；".join(i["detail"] for i in issues))
    next_state["active_reasons"] = reason_keys
    next_state["last_sent_ts"] = now_ts
    return [
        {
            "code": "backup_failed",
            "reasons": reason_keys,
            "detail": detail,
        }
    ], next_state


def dispatch_pg_basebackup_alerts(
    job: dict[str, Any],
    *,
    state_file: Path | None = None,
    gateway_url: str = "",
    service_token: str = "",
    gateway_env_file: Path | None = None,
    now: datetime | None = None,
    tz: Any = UTC,
    incr_max_age_hours: float = DEFAULT_PG_BASEBACKUP_INCR_MAX_AGE_HOURS,
    full_max_age_hours: float = DEFAULT_PG_BASEBACKUP_FULL_MAX_AGE_HOURS,
    cooldown_seconds: int = DEFAULT_PG_BASEBACKUP_ALERT_COOLDOWN_SECONDS,
    sender: Callable[[str, str], tuple[bool, int | None, str | None]] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate and dispatch deduplicated PostgreSQL incremental backup alerts via existing gateway channel."""
    state: dict[str, Any] = {}
    if state_file is not None and state_file.is_file():
        try:
            loaded = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = loaded
        except Exception:
            state = {}

    alerts, next_state = evaluate_pg_basebackup_alerts(
        job,
        state=state,
        now=now,
        tz=tz,
        incr_max_age_hours=incr_max_age_hours,
        full_max_age_hours=full_max_age_hours,
        cooldown_seconds=cooldown_seconds,
    )
    if not alerts:
        if state_file is not None and state.get("active_reasons") and not next_state.get("active_reasons"):
            try:
                write_ops_status_atomic(state_file, next_state)
            except Exception:
                pass
        return []

    eff_gw, eff_tok = gateway_url, service_token
    if sender is None:
        eff_gw, eff_tok = resolve_ops_alert_transport(
            gateway_url=gateway_url,
            service_token=service_token,
            gateway_env_file=gateway_env_file,
        )
        if not eff_gw or not eff_tok:
            return []

    dispatched: list[dict[str, Any]] = []
    for alert in alerts:
        code = str(alert["code"])
        detail = str(alert["detail"])
        try:
            if sender is not None:
                ok, status, err = sender(code, detail)
            else:
                ok, status, err = post_gateway_ops_alert(
                    code,
                    detail,
                    gateway_url=eff_gw,
                    service_token=eff_tok,
                )
        except Exception as exc:
            ok, status, err = False, None, f"{type(exc).__name__}: {exc}"
        if ok and state_file is not None:
            try:
                write_ops_status_atomic(state_file, next_state)
            except Exception:
                pass
        dispatched.append({**alert, "ok": ok, "status": status, "error": err})
    return dispatched


def inspect_backend_watchdog_job(
    *,
    backend_watchdog_plist_file: Path,
    watchdog_failures_file: Path,
    launchctl_bin: str | None = None,
    uid: int | None = None,
) -> dict[str, Any]:
    """Inspect ``com.dalton.backend-watchdog`` launchd status, failures file, and next interval."""
    job: dict[str, Any] = {
        "key": "ops-backend-watchdog",
        "kind": "ops_backend_watchdog",
        "scope": "ops",
        "title": "后端看门狗",
        "description": "宿主机 launchd 监控后端与桥接服务健康状态",
        "status": "unknown",
        "last_run_at": None,
        "last_result": None,
        "next_run_at": None,
        "can_toggle": False,
        "can_run_now": False,
    }
    try:
        job["status"] = probe_launchd_label_status(
            "com.dalton.backend-watchdog",
            uid=uid,
            launchctl_bin=launchctl_bin,
        )
    except Exception:
        job["status"] = "unknown"

    start_interval = 60
    try:
        plist_data = load_plist_dict(backend_watchdog_plist_file)
        if isinstance(plist_data, dict):
            raw_iv = plist_data.get("StartInterval")
            if isinstance(raw_iv, int) and not isinstance(raw_iv, bool) and raw_iv > 0:
                start_interval = raw_iv
    except Exception:
        pass

    try:
        if watchdog_failures_file.is_file():
            mtime = watchdog_failures_file.stat().st_mtime
            last_run_dt = datetime.fromtimestamp(mtime).astimezone()
            job["last_run_at"] = last_run_dt.isoformat()
            raw_text = watchdog_failures_file.read_text(encoding="utf-8", errors="replace").strip()
            if raw_text.isascii() and raw_text.isdigit():
                count = int(raw_text)
                job["last_result"] = "健康" if count == 0 else f"连续失败 {count} 次"
            else:
                job["last_result"] = None
            job["next_run_at"] = (
                last_run_dt + timedelta(seconds=start_interval)
            ).isoformat()
    except Exception:
        pass

    return job


MONITOR_PUBLISH_ISSUE_STATUSES: tuple[str, ...] = (
    "failed",
    "partial_failed",
    "disabled",
)


def query_monitor_publish_issue_rows(
    pg_dsn: str,
    *,
    psql_bin: str | None = None,
    lookback_hours: int = 24,
) -> list[dict[str, Any]]:
    """Query recent terminal monitor publish issues from ``dalton_data_task_runs`` via ``psql`` (excluding ``superseded``)."""
    clean_dsn = str(pg_dsn or "").strip()
    if not clean_dsn:
        return []
    bin_path = psql_bin or os.environ.get("PSQL_BIN", "").strip() or "psql"
    hours = max(1, int(lookback_hours))
    sql_query = (
        "SELECT COALESCE(json_agg(t), '[]'::json) FROM ("
        "SELECT run_id::text AS run_id, job_key, monitor_publish_status, "
        "completed_at, monitor_publish_detail->>'last_error' AS last_error "
        "FROM dalton_data_task_runs "
        "WHERE monitor_publish_status IN ('failed', 'partial_failed', 'disabled') "
        f"AND COALESCE(completed_at, updated_at) >= NOW() - INTERVAL '{hours} hours' "
        "ORDER BY COALESCE(completed_at, updated_at) DESC LIMIT 20"
        ") t;"
    )
    res = subprocess.run(
        [bin_path, clean_dsn, "-At", "-c", sql_query],
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"psql exited {res.returncode}")
    raw = res.stdout.strip()
    if not raw:
        return []
    parsed = json.loads(raw)
    return [row for row in parsed if isinstance(row, dict)] if isinstance(parsed, list) else []


def inspect_monitor_publish_job(
    *,
    pg_dsn: str | None = None,
    issue_rows: list[dict[str, Any]] | None = None,
    psql_bin: str | None = None,
    lookback_hours: int = 24,
) -> dict[str, Any]:
    """Summarize ``dalton_data_task_runs.monitor_publish_status IN ('failed','partial_failed','disabled')`` (excluding ``superseded``)."""
    job: dict[str, Any] = {
        "key": "ops-monitor-publish",
        "kind": "ops_monitor_publish",
        "scope": "ops",
        "title": "看板发布核验",
        "description": "汇总数据任务看板发布终态失败或禁用记录（排除正常取代 superseded）",
        "status": "unknown",
        "last_run_at": None,
        "last_result": None,
        "next_run_at": None,
        "can_toggle": False,
        "can_run_now": False,
        "issue_count": 0,
        "issues": [],
    }
    try:
        rows = (
            issue_rows
            if issue_rows is not None
            else query_monitor_publish_issue_rows(
                pg_dsn or "",
                psql_bin=psql_bin,
                lookback_hours=lookback_hours,
            )
        )
    except Exception as exc:
        job["status"] = "unknown"
        job["last_result"] = _scrub_local_paths(f"查询失败：{exc}")
        return job

    filtered = [
        r
        for r in rows
        if str(r.get("monitor_publish_status") or "").strip() in MONITOR_PUBLISH_ISSUE_STATUSES
    ]
    job["issue_count"] = len(filtered)
    job["issues"] = [
        {
            "run_id": str(r.get("run_id") or ""),
            "job_key": str(r.get("job_key") or ""),
            "monitor_publish_status": str(r.get("monitor_publish_status") or ""),
            "completed_at": r.get("completed_at"),
            "last_error": _scrub_local_paths(r.get("last_error")) or None,
        }
        for r in filtered[:10]
    ]
    if not filtered:
        job["status"] = "on"
        job["last_result"] = "健康（无终态发布失败）"
    else:
        job["status"] = "partial"
        job["last_run_at"] = filtered[0].get("completed_at")
        summary_items = [
            f"{r.get('job_key')}({r.get('monitor_publish_status')})"
            for r in filtered[:5]
        ]
        job["last_result"] = _scrub_local_paths(
            f"近 {lookback_hours}h 异常 {len(filtered)} 条：" + "，".join(summary_items)
        )
    return job


def collect_ops_jobs(
    *,
    pg_backup_log_file: Path,
    pg_backup_plist_file: Path,
    backend_watchdog_plist_file: Path,
    watchdog_failures_file: Path,
    now: datetime | None = None,
    launchctl_bin: str | None = None,
    uid: int | None = None,
    localtime_path: Path = Path("/etc/localtime"),
    monitor_pg_dsn: str | None = None,
    monitor_issue_rows: list[dict[str, Any]] | None = None,
    pg_basebackup_dir: Path | None = None,
    pg_basebackup_plist_file: Path | None = None,
    pg_basebackup_incr_max_age_hours: float = DEFAULT_PG_BASEBACKUP_INCR_MAX_AGE_HOURS,
    pg_basebackup_full_max_age_hours: float = DEFAULT_PG_BASEBACKUP_FULL_MAX_AGE_HOURS,
) -> list[dict[str, Any]]:
    """Collect read-only operational job snapshots."""
    jobs = [
        inspect_pg_backup_job(
            pg_backup_log_file=pg_backup_log_file,
            pg_backup_plist_file=pg_backup_plist_file,
            now=now,
            launchctl_bin=launchctl_bin,
            uid=uid,
            localtime_path=localtime_path,
        ),
        inspect_backend_watchdog_job(
            backend_watchdog_plist_file=backend_watchdog_plist_file,
            watchdog_failures_file=watchdog_failures_file,
            launchctl_bin=launchctl_bin,
            uid=uid,
        ),
    ]
    if pg_basebackup_dir is not None or pg_basebackup_plist_file is not None:
        eff_plist = pg_basebackup_plist_file or Path(
            os.path.expanduser("~/Library/LaunchAgents/com.dalton.pg-basebackup.plist")
        )
        jobs.append(
            inspect_pg_basebackup_job(
                pg_basebackup_dir=pg_basebackup_dir,
                pg_basebackup_plist_file=eff_plist,
                now=now,
                launchctl_bin=launchctl_bin,
                uid=uid,
                localtime_path=localtime_path,
                incr_max_age_hours=pg_basebackup_incr_max_age_hours,
                full_max_age_hours=pg_basebackup_full_max_age_hours,
            )
        )
    # Production backend reads ``ops-monitor-publish`` directly from its existing
    # PostgreSQL pool (``src/dalton/autonomy/system_jobs.py``) without extra DSN config.
    # The exporter only appends it when an explicit caller passes rows or a DSN.
    eff_dsn = (monitor_pg_dsn or "").strip()
    if monitor_issue_rows is not None or eff_dsn:
        jobs.append(
            inspect_monitor_publish_job(
                pg_dsn=eff_dsn,
                issue_rows=monitor_issue_rows,
            )
        )
    return jobs


def build_ops_status_payload(
    jobs: list[dict[str, Any]],
    *,
    generated_at: datetime | None = None,
    ttl_seconds: int = DEFAULT_OPS_STATUS_TTL_SECONDS,
    host_platform: str | None = None,
    redis_diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Wrap collected ops jobs into the versioned ``ops_jobs_status.json`` schema."""
    ts = (generated_at or datetime.now(UTC)).astimezone(UTC)
    plat = (
        str(host_platform).strip().lower()
        if host_platform
        else (
            str(os.environ.get("DALTON_HOST_PLATFORM") or "").strip().lower()
            or ("macos" if sys.platform == "darwin" else "linux")
        )
    )
    eff_ttl = max(1, int(ttl_seconds))
    payload: dict[str, Any] = {
        "schema_version": OPS_STATUS_SCHEMA_VERSION,
        "generated_at": ts.isoformat(),
        "host_platform": plat,
        "exporter": EXPORTER_LABEL,
        "ttl_seconds": eff_ttl,
        "jobs": jobs,
    }
    if redis_diagnostics is not None:
        payload["redis_diagnostics"] = redis_diagnostics
    return payload


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def aggregate_redis_diagnostics(
    diag_dir: Path,
    *,
    now: datetime | None = None,
    stale_worker_seconds: int = DEFAULT_REDIS_DIAG_STALE_SECONDS,
    stale_server_seconds: int = DEFAULT_REDIS_SERVER_STALE_SECONDS,
    prune_stale: bool = True,
) -> dict[str, Any]:
    """Merge ``redis_diag_server.json`` and active ``redis_diag_worker_*.json`` (stdlib-only)."""
    now_dt = (now or datetime.now(UTC)).astimezone(UTC)
    server_data: dict[str, Any] | None = None
    server_path = diag_dir / "redis_diag_server.json"
    if server_path.is_file():
        try:
            loaded = json.loads(server_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                written_dt = _parse_iso_utc(loaded.get("written_at") or loaded.get("updated_at"))
                if written_dt is not None:
                    server_age_s = (now_dt - written_dt).total_seconds()
                    if server_age_s <= stale_server_seconds:
                        server_data = loaded
        except Exception:
            server_data = None

    workers: list[dict[str, Any]] = []
    pruned_files: list[str] = []
    if diag_dir.is_dir():
        for wf in sorted(diag_dir.glob("redis_diag_worker_*.json")):
            try:
                loaded = json.loads(wf.read_text(encoding="utf-8"))
                if not isinstance(loaded, dict):
                    raise ValueError("worker file is not an object")
                updated_dt = _parse_iso_utc(loaded.get("updated_at"))
                if updated_dt is None:
                    raise ValueError("missing updated_at")
                age_s = (now_dt - updated_dt).total_seconds()
                if age_s > stale_worker_seconds:
                    if prune_stale:
                        try:
                            wf.unlink()
                            pruned_files.append(wf.name)
                        except OSError:
                            pass
                    continue
                workers.append(loaded)
            except Exception:
                if prune_stale:
                    try:
                        if (now_dt.timestamp() - wf.stat().st_mtime) > stale_worker_seconds:
                            wf.unlink()
                            pruned_files.append(wf.name)
                    except OSError:
                        pass

    total_slow = 0
    total_timeout = 0
    total_recovered = 0
    total_transport_lost_5m = 0
    total_transport_lost_ever = 0
    total_large_payloads = 0
    total_active_subagent_streams = 0
    max_total_ms = 0.0
    max_pool_queue_ms = 0.0
    max_health_check_ms = 0.0
    max_acquire_ms = 0.0
    max_wire_ms = 0.0
    max_payload_bytes = 0
    max_pool_util = 0.0
    max_pool_util_target: str | None = None
    max_lag_5s = 0.0
    max_lag_60s = 0.0
    max_hb_age = 0.0
    latest_transport_lost_at = ""

    for w in workers:
        counts = w.get("counts") or {}
        lat = w.get("latency_5m") or {}
        lag = w.get("loop_lag") or {}
        pools = w.get("pools") or {}

        total_slow += int(counts.get("slow_writes_5m", 0) or 0)
        total_timeout += int(counts.get("timeout_errors_5m", 0) or 0)
        total_recovered += int(counts.get("recovered_writes_5m", 0) or 0)
        total_transport_lost_5m += int(counts.get("transport_lost_5m", 0) or 0)
        total_transport_lost_ever += int(counts.get("transport_lost_total", 0) or 0)
        total_large_payloads += int(counts.get("large_payloads_5m", 0) or 0)
        total_active_subagent_streams += int(counts.get("active_subagent_streams", 0) or 0)

        tl_at = str(w.get("last_transport_lost_at") or "")
        if tl_at and tl_at > latest_transport_lost_at:
            latest_transport_lost_at = tl_at

        max_total_ms = max(max_total_ms, float(lat.get("max_total_ms", 0.0) or 0.0))
        max_pool_queue_ms = max(max_pool_queue_ms, float(lat.get("max_pool_queue_ms", 0.0) or 0.0))
        max_health_check_ms = max(max_health_check_ms, float(lat.get("max_health_check_ms", 0.0) or 0.0))
        max_acquire_ms = max(max_acquire_ms, float(lat.get("max_acquire_ms", 0.0) or 0.0))
        max_wire_ms = max(max_wire_ms, float(lat.get("max_wire_ms", 0.0) or 0.0))
        max_payload_bytes = max(max_payload_bytes, int(lat.get("max_payload_bytes", 0) or 0))

        max_lag_5s = max(max_lag_5s, float(lag.get("max_5s_ms", 0.0) or 0.0))
        max_lag_60s = max(max_lag_60s, float(lag.get("max_60s_ms", 0.0) or 0.0))
        max_hb_age = max(max_hb_age, float(lag.get("last_heartbeat_age_ms", 0.0) or 0.0))

        if isinstance(pools, dict):
            for pool_name, pool_stats in pools.items():
                if not isinstance(pool_stats, dict):
                    continue
                util = float(pool_stats.get("utilization", 0.0) or 0.0)
                if util > max_pool_util:
                    max_pool_util = util
                    max_pool_util_target = f"{w.get('worker_id')}:{pool_name}"

    return {
        "schema_version": 1,
        "generated_at": now_dt.isoformat(),
        "stale_worker_seconds": int(stale_worker_seconds),
        "stale_server_seconds": int(stale_server_seconds),
        "pruned_worker_files": pruned_files,
        "cluster": {
            "active_worker_count": len(workers),
            "total_slow_writes_5m": total_slow,
            "total_timeout_errors_5m": total_timeout,
            "total_recovered_writes_5m": total_recovered,
            "total_transport_lost_5m": total_transport_lost_5m,
            "total_transport_lost_ever": total_transport_lost_ever,
            "last_transport_lost_at": latest_transport_lost_at or None,
            "total_large_payloads_5m": total_large_payloads,
            "total_active_subagent_streams": total_active_subagent_streams,
            "max_total_ms": round(max_total_ms, 2),
            "max_pool_queue_ms": round(max_pool_queue_ms, 2),
            "max_health_check_ms": round(max_health_check_ms, 2),
            "max_acquire_ms": round(max_acquire_ms, 2),
            "max_wire_ms": round(max_wire_ms, 2),
            "max_payload_bytes_5m": max_payload_bytes,
            "max_pool_utilization": round(max_pool_util, 4),
            "max_pool_utilization_target": max_pool_util_target,
            "max_loop_lag_5s_ms": round(max_lag_5s, 2),
            "max_loop_lag_60s_ms": round(max_lag_60s, 2),
            "max_heartbeat_age_ms": round(max_hb_age, 2),
        },
        "server": server_data,
        "workers": workers,
    }


def _read_env_file_var(env_file: Path, key: str) -> str:
    """Read one KEY=VALUE entry from an owner-only env file (refuses symlinks)."""
    if not env_file.is_file() or env_file.is_symlink():
        return ""
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        k, v = line.split("=", 1)
        if k.strip() != key:
            continue
        val = v.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        return val.strip()
    return ""


def _normalize_gateway_base_url(raw: str) -> str:
    cleaned = raw.strip().rstrip("/")
    suffix = "/internal/ops-alerts"
    if cleaned.endswith(suffix):
        cleaned = cleaned[: -len(suffix)].rstrip("/")
    return cleaned


def resolve_ops_alert_transport(
    *,
    gateway_url: str = "",
    service_token: str = "",
    gateway_env_file: Path | None = None,
) -> tuple[str, str]:
    """Resolve Everflow loopback ops-alert gateway URL and service token.

    Matches ``watchdog.sh`` / ``channel-gateway.plist``:
    - Gateway URL: explicit arg -> ``DALTON_CHANNEL_GATEWAY_URL`` -> ``DALTON_OPS_ALERTS_URL``
      -> ``channel-gateway.env`` -> ``http://127.0.0.1:8962``.
    - Service token: explicit arg -> ``INTERNAL_SERVICE_TOKEN`` env ->
      ``INTERNAL_SERVICE_TOKEN`` from ``DALTON_CHANNEL_GATEWAY_ENV_FILE``
      (default ``~/.config/dalton/channel-gateway.env``).
    """
    env_file = gateway_env_file
    if env_file is None:
        raw_env_file = os.environ.get("DALTON_CHANNEL_GATEWAY_ENV_FILE", "").strip()
        env_file = (
            Path(raw_env_file).expanduser()
            if raw_env_file
            else Path.home() / ".config" / "dalton" / "channel-gateway.env"
        )

    eff_gw = (
        _normalize_gateway_base_url(gateway_url)
        or _normalize_gateway_base_url(os.environ.get("DALTON_CHANNEL_GATEWAY_URL", ""))
        or _normalize_gateway_base_url(os.environ.get("DALTON_OPS_ALERTS_URL", ""))
        or _normalize_gateway_base_url(_read_env_file_var(env_file, "DALTON_CHANNEL_GATEWAY_URL"))
        or _normalize_gateway_base_url(_read_env_file_var(env_file, "DALTON_OPS_ALERTS_URL"))
        or DEFAULT_GATEWAY_URL
    )
    eff_tok = (
        service_token.strip()
        or os.environ.get("INTERNAL_SERVICE_TOKEN", "").strip()
        or _read_env_file_var(env_file, "INTERNAL_SERVICE_TOKEN")
    )
    return eff_gw, eff_tok


def _evaluate_redis_diag_alerts_with_patches(
    summary: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
    now: datetime | None = None,
    p1_window_seconds: int = 300,
    p2_cooldown_seconds: int = DEFAULT_REDIS_ALERT_COOLDOWN_SECONDS,
    p3_cooldown_seconds: int = DEFAULT_REDIS_ALERT_COOLDOWN_SECONDS,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Evaluate cluster-level P1/P2/P3 alerts, attaching per-alert ``state_update`` patches."""
    now_dt = (now or datetime.now(UTC)).astimezone(UTC)
    now_ts = now_dt.timestamp()
    cur_state = dict(state or {})
    next_state = dict(cur_state)
    alerts: list[dict[str, Any]] = []

    cluster = summary.get("cluster") or {}
    server = summary.get("server") or {}
    workers = summary.get("workers") or []

    active_worker_totals: dict[str, int] = {}
    for w in workers:
        if not isinstance(w, dict):
            continue
        wid = str(w.get("worker_id") or "").strip()
        if not wid:
            continue
        w_counts = w.get("counts") or {}
        active_worker_totals[wid] = int(w_counts.get("transport_lost_total", 0) or 0)

    tl_5m = int(cluster.get("total_transport_lost_5m", 0) or 0)
    tl_ever = int(cluster.get("total_transport_lost_ever", 0) or 0)
    tl_at = str(cluster.get("last_transport_lost_at") or "")
    if tl_5m >= 1:
        event_key = f"{tl_ever}:{tl_at}" if (tl_ever or tl_at) else f"5m:{tl_5m}"
        prev_key = str(cur_state.get("p1_last_event_key") or "")
        prev_ts = float(cur_state.get("p1_last_sent_ts", 0.0) or 0.0)
        prev_ever = int(cur_state.get("p1_last_ever", 0) or 0)
        prev_tl_at = str(cur_state.get("p1_last_transport_lost_at") or "")
        prev_worker_totals = cur_state.get("p1_worker_totals")
        if not isinstance(prev_worker_totals, dict):
            prev_worker_totals = {}
        same_window = (now_ts - prev_ts) < p1_window_seconds
        worker_new_incident = any(
            cnt > int(prev_worker_totals.get(wid, 0) or 0)
            for wid, cnt in active_worker_totals.items()
            if cnt > 0
        )
        ts_new_incident = bool(tl_at and prev_tl_at and tl_at > prev_tl_at)
        cluster_new_incident = (not active_worker_totals) and (tl_ever > prev_ever)
        has_new_incident = (
            worker_new_incident
            or ts_new_incident
            or cluster_new_incident
            or (event_key != prev_key and not same_window)
        )
        if not prev_ts or has_new_incident:
            p1_patch: dict[str, Any] = {
                "p1_last_event_key": event_key,
                "p1_last_ever": tl_ever,
                "p1_last_transport_lost_at": tl_at,
                "p1_last_sent_ts": now_ts,
                "p1_worker_totals": active_worker_totals,
            }
            alerts.append(
                {
                    "severity": "P1",
                    "code": "redis_diag_p1",
                    "detail": (
                        f"集群 5 分钟内发生 transport_lost={tl_5m} 次"
                        f"（active_workers={cluster.get('active_worker_count', 0)}, "
                        f"max_wire_ms={cluster.get('max_wire_ms', 0)}, "
                        f"max_acquire_ms={cluster.get('max_acquire_ms', 0)}, "
                        f"max_loop_lag_5s_ms={cluster.get('max_loop_lag_5s_ms', 0)}）"
                    ),
                    "_state_update": p1_patch,
                }
            )
            next_state.update(p1_patch)

    p2_reasons: list[str] = []
    recovered_5m = int(cluster.get("total_recovered_writes_5m", 0) or 0)
    if recovered_5m >= REDIS_DIAG_P2_RECOVERED_THRESHOLD:
        p2_reasons.append(f"recovered_5m={recovered_5m}")
    max_pool_util = float(cluster.get("max_pool_utilization", 0.0) or 0.0)
    if max_pool_util >= REDIS_DIAG_P2_POOL_UTIL_THRESHOLD:
        p2_reasons.append(f"pool_util={int(round(max_pool_util * 100))}%")
    max_lag_ms = max(
        float(cluster.get("max_loop_lag_5s_ms", 0.0) or 0.0),
        float(cluster.get("max_loop_lag_60s_ms", 0.0) or 0.0),
        float(cluster.get("max_heartbeat_age_ms", 0.0) or 0.0),
    )
    if max_lag_ms >= REDIS_DIAG_P2_LOOP_LAG_MS_THRESHOLD:
        p2_reasons.append(f"loop_lag_ms={round(max_lag_ms, 1)}")
    latest_fork_usec = int(((server.get("stats") or {}).get("latest_fork_usec", 0)) or 0)
    if latest_fork_usec >= REDIS_DIAG_P2_FORK_USEC_THRESHOLD:
        p2_reasons.append(f"latest_fork_usec={latest_fork_usec}")

    # Only count NEW >=100ms slowlog entries so lingering IDs in Redis SLOWLOG do not re-alert every 30m.
    prev_slow_id = int(cur_state.get("p2_last_slowlog_id", -1))
    prev_slow_ts = int(cur_state.get("p2_last_slowlog_start_time", 0) or 0)
    slowlog = server.get("slowlog") or []
    new_slow_over: list[dict[str, Any]] = []
    for e in slowlog:
        if not isinstance(e, dict):
            continue
        if int(e.get("duration_us", 0) or 0) < REDIS_DIAG_P2_SLOWLOG_US_THRESHOLD:
            continue
        eid_raw = e.get("id")
        ets = int(e.get("start_time", 0) or 0)
        if eid_raw is not None:
            eid = int(eid_raw)
            if prev_slow_id < 0 or eid > prev_slow_id or (ets > 0 and prev_slow_ts > 0 and ets > prev_slow_ts):
                new_slow_over.append(e)
        else:
            if (prev_slow_id < 0 and prev_slow_ts == 0) or (ets > prev_slow_ts):
                new_slow_over.append(e)

    p2_slowlog_patch: dict[str, Any] = {}
    if new_slow_over:
        max_slow_ms = max(round(int(e.get("duration_us", 0) or 0) / 1000.0, 1) for e in new_slow_over)
        p2_reasons.append(f"slowlog_ge_100ms={len(new_slow_over)}(max={max_slow_ms}ms)")
        latest_entry = max(
            new_slow_over,
            key=lambda e: (
                int(e.get("start_time", 0) or 0),
                int(e.get("id", -1) if e.get("id") is not None else -1),
            ),
        )
        if latest_entry.get("id") is not None:
            p2_slowlog_patch["p2_last_slowlog_id"] = int(latest_entry["id"])
        latest_ets = int(latest_entry.get("start_time", 0) or 0)
        if latest_ets > prev_slow_ts:
            p2_slowlog_patch["p2_last_slowlog_start_time"] = latest_ets

    if p2_reasons:
        prev_p2_ts = float(cur_state.get("p2_last_sent_ts", 0.0) or 0.0)
        if not prev_p2_ts or (now_ts - prev_p2_ts) >= p2_cooldown_seconds:
            p2_patch = {"p2_last_sent_ts": now_ts, **p2_slowlog_patch}
            alerts.append(
                {
                    "severity": "P2",
                    "code": "redis_diag_p2",
                    "detail": "Redis 写入链路退化：" + "，".join(p2_reasons),
                    "_state_update": p2_patch,
                }
            )
            next_state.update(p2_patch)

    max_payload = int(cluster.get("max_payload_bytes_5m", 0) or 0)
    if max_payload >= REDIS_DIAG_LARGE_PAYLOAD_BYTES:
        prev_p3_ts = float(cur_state.get("p3_last_sent_ts", 0.0) or 0.0)
        if not prev_p3_ts or (now_ts - prev_p3_ts) >= p3_cooldown_seconds:
            p3_patch = {"p3_last_sent_ts": now_ts}
            alerts.append(
                {
                    "severity": "P3",
                    "code": "redis_diag_p3",
                    "detail": f"检测到超大单帧载荷 payload_bytes={max_payload}（阈值 {REDIS_DIAG_LARGE_PAYLOAD_BYTES}）",
                    "_state_update": p3_patch,
                }
            )
            next_state.update(p3_patch)

    return alerts, next_state


def evaluate_redis_diag_alerts(
    summary: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
    now: datetime | None = None,
    p1_window_seconds: int = 300,
    p2_cooldown_seconds: int = DEFAULT_REDIS_ALERT_COOLDOWN_SECONDS,
    p3_cooldown_seconds: int = DEFAULT_REDIS_ALERT_COOLDOWN_SECONDS,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Evaluate cluster-level P1/P2/P3 alerts with event-window / 30-minute cooldown dedup."""
    raw_alerts, next_state = _evaluate_redis_diag_alerts_with_patches(
        summary,
        state=state,
        now=now,
        p1_window_seconds=p1_window_seconds,
        p2_cooldown_seconds=p2_cooldown_seconds,
        p3_cooldown_seconds=p3_cooldown_seconds,
    )
    clean_alerts = [{k: v for k, v in a.items() if k != "_state_update"} for a in raw_alerts]
    return clean_alerts, next_state


def post_gateway_ops_alert(
    code: str,
    detail: str,
    *,
    gateway_url: str,
    service_token: str,
    timeout_s: float = DEFAULT_GATEWAY_ALERT_TIMEOUT_SECONDS,
) -> tuple[bool, int | None, str | None]:
    """Post one alert to loopback ``POST {gateway_url}/internal/ops-alerts``."""
    if not gateway_url or not service_token:
        return False, None, "gateway_url or service_token not configured"
    url = f"{gateway_url.rstrip('/')}/internal/ops-alerts"
    body = json.dumps({"code": code, "detail": detail}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Service-Token": service_token,
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            return 200 <= resp.status < 300, int(resp.status), None
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:200]
        return False, int(exc.code), f"HTTP {exc.code}: {err_body}"
    except urllib.error.URLError as exc:
        return False, None, f"URLError: {exc.reason}"
    except (TimeoutError, http.client.HTTPException, OSError) as exc:
        return False, None, f"{type(exc).__name__}: {exc}"


def dispatch_redis_diag_alerts(
    summary: dict[str, Any],
    *,
    state_file: Path | None = None,
    gateway_url: str = "",
    service_token: str = "",
    gateway_env_file: Path | None = None,
    now: datetime | None = None,
    sender: Callable[[str, str], tuple[bool, int | None, str | None]] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate and dispatch deduplicated cluster-level Redis diagnostic alerts.

    Cooldown / dedup state for each alert (P1/P2/P3) is committed to disk
    IMMEDIATELY after that individual alert succeeds (``ok is True``), so a
    subsequent alert timeout or crash never loses already-delivered cooldowns.
    """
    state: dict[str, Any] = {}
    if state_file is not None and state_file.is_file():
        try:
            loaded = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = loaded
        except Exception:
            state = {}

    alerts, _ = _evaluate_redis_diag_alerts_with_patches(summary, state=state, now=now)
    dispatched: list[dict[str, Any]] = []
    if not alerts:
        return dispatched

    eff_gw, eff_tok = gateway_url, service_token
    if sender is None:
        eff_gw, eff_tok = resolve_ops_alert_transport(
            gateway_url=gateway_url,
            service_token=service_token,
            gateway_env_file=gateway_env_file,
        )
        if not eff_gw or not eff_tok:
            return dispatched

    committed_state = dict(state)
    for raw_alert in alerts:
        state_patch = raw_alert.get("_state_update") or {}
        alert = {k: v for k, v in raw_alert.items() if k != "_state_update"}
        code = str(alert["code"])
        detail = str(alert["detail"])
        try:
            if sender is not None:
                ok, status, err = sender(code, detail)
            else:
                ok, status, err = post_gateway_ops_alert(
                    code,
                    detail,
                    gateway_url=eff_gw,
                    service_token=eff_tok,
                )
        except Exception as exc:
            ok, status, err = False, None, f"{type(exc).__name__}: {exc}"
        if ok:
            committed_state.update(state_patch)
            if state_file is not None:
                try:
                    write_ops_status_atomic(state_file, committed_state)
                except Exception:
                    pass
        dispatched.append({**alert, "ok": ok, "status": status, "error": err})

    return dispatched


def _fetch_health_json(
    url: str,
    timeout_s: float = 3.0,
    *,
    bearer_token: str | None = None,
) -> tuple[int | None, dict[str, Any] | None]:
    """Fetch a local health JSON payload without using outbound proxies (the token stays on loopback)."""
    cleaned = str(url or "").strip()
    if not cleaned:
        return None, None
    headers = {"Accept": "application/json"}
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    req = urllib.request.Request(cleaned, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            status = int(getattr(resp, "status", 200))
            body = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(body)
            return status, parsed if isinstance(parsed, dict) else None
    except urllib.error.HTTPError as exc:
        try:
            parsed = json.loads(exc.read().decode("utf-8", errors="replace"))
        except Exception:
            parsed = None
        return int(exc.code), parsed if isinstance(parsed, dict) else None
    except Exception:
        return None, None


def _research_host_base_url(url: str) -> str:
    """Derive the research-host base URL from a base, `/healthz`, or `/admin/health` URL."""
    cleaned = str(url or "").strip().rstrip("/")
    for suffix in ("/admin/health", "/healthz"):
        if cleaned.endswith(suffix):
            return cleaned[: -len(suffix)].rstrip("/")
    return cleaned


def _fetch_research_host_health_json(
    url: str,
    *,
    timeout_s: float = 3.0,
    admin_token: str | None = None,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> tuple[int | None, dict[str, Any] | None, str | None]:
    """Fetch full research-host `/admin/health` JSON (token from preflight's resolver, request without proxies)."""
    rh_base = _research_host_base_url(url)
    if not rh_base:
        return None, None, None
    preflight = _import_preflight()
    tok = (
        str(admin_token).strip()
        if admin_token is not None
        else preflight._resolve_research_host_admin_token(
            repo_root=repo_root if repo_root is not None else _repo_root_default(),
            home_dir=home_dir,
        )
    )
    if not tok:
        return None, None, "missing_admin_token"
    status, health_dict = _fetch_health_json(
        f"{rh_base.rstrip('/')}/admin/health",
        timeout_s=timeout_s,
        bearer_token=tok,
    )
    if status != 200 or health_dict is None:
        if status is not None and status != 200:
            return status, health_dict, f"http_{status}"
        return status, health_dict, "admin_health_fetch_failed"
    return status, health_dict, None


def _accumulate_nested_counter_map_checked(
    accumulated: dict[str, dict[str, int]],
    prev_raw: dict[str, dict[str, int]],
    curr_raw: dict[str, Any],
    *,
    boot_changed: bool,
    prev_boot_final_raw: dict[str, Any] | None = None,
    field_name: str = "",
    ts_iso: str = "",
    boot_id: str | None = None,
) -> tuple[dict[str, dict[str, int]], list[dict[str, Any]]]:
    """Compute restart-aware monotonic deltas, reconciling previous boot tail counters & recording regressions.

    - Same boot_id (`boot_changed=False`): delta = `cur - prev`; any `cur < prev` (or disappeared positive
      counter) is recorded in `regressions` so downstream gates can fail closed.
    - Boot changed with valid `prev_boot_final_raw`: first adds the tail delta (`prev_final - prev_raw`)
      of the previous boot_id before exit (recording regressions if `prev_final < prev_raw`), then adds
      the new process's `cur_raw`.
    - Boot changed without `prev_boot_final_raw`: adds `cur_raw` (caller separately records an
      unreconciled boot-change gap so pre-restart traffic can never be silently treated as zero).
    """
    regressions: list[dict[str, Any]] = []
    if boot_changed and isinstance(prev_boot_final_raw, dict):
        all_prev_keys = set(prev_raw.keys()) | {
            str(k) for k, v in prev_boot_final_raw.items() if isinstance(v, dict)
        }
        for k_str in sorted(all_prev_keys):
            p_bucket = prev_raw.get(k_str, {}) if isinstance(prev_raw.get(k_str), dict) else {}
            f_bucket = (
                prev_boot_final_raw.get(k_str, {})
                if isinstance(prev_boot_final_raw.get(k_str), dict)
                else {}
            )
            acc_bucket = accumulated.setdefault(k_str, {})
            all_metrics = set(p_bucket.keys()) | {
                str(mk)
                for mk, mv in f_bucket.items()
                if not isinstance(mv, bool) and isinstance(mv, (int, float))
            }
            for mk in sorted(all_metrics):
                prev_int = max(0, int(p_bucket.get(mk, 0)))
                raw_fv = f_bucket.get(mk, 0)
                final_int = (
                    max(0, int(raw_fv))
                    if not isinstance(raw_fv, bool) and isinstance(raw_fv, (int, float))
                    else 0
                )
                if final_int < prev_int:
                    regressions.append(
                        {
                            "at": ts_iso,
                            "boot_id": boot_id,
                            "field": field_name,
                            "key": k_str,
                            "metric": mk,
                            "prev": prev_int,
                            "current": final_int,
                            "reason": "previous_boot_final_below_last_sample",
                        }
                    )
                else:
                    acc_bucket[mk] = int(acc_bucket.get(mk, 0)) + (final_int - prev_int)

    next_raw: dict[str, dict[str, int]] = {}
    if not isinstance(curr_raw, dict):
        return next_raw, regressions

    if not boot_changed:
        for pk, p_bucket in prev_raw.items():
            if not isinstance(p_bucket, dict):
                continue
            cur_bucket_check = curr_raw.get(pk)
            if not isinstance(cur_bucket_check, dict):
                for mk, pv in p_bucket.items():
                    if int(pv or 0) > 0:
                        regressions.append(
                            {
                                "at": ts_iso,
                                "boot_id": boot_id,
                                "field": field_name,
                                "key": str(pk),
                                "metric": str(mk),
                                "prev": int(pv),
                                "current": 0,
                                "reason": "counter_bucket_disappeared_same_boot",
                            }
                        )

    for key, val in curr_raw.items():
        if not isinstance(val, dict):
            continue
        k_str = str(key)
        acc_bucket = accumulated.setdefault(k_str, {})
        prev_bucket = {} if boot_changed else (prev_raw.get(k_str, {}) if isinstance(prev_raw.get(k_str), dict) else {})
        cur_clean: dict[str, int] = {}
        for metric_k, metric_v in val.items():
            if isinstance(metric_v, bool) or not isinstance(metric_v, (int, float)):
                continue
            mk_str = str(metric_k)
            cur_int = max(0, int(metric_v))
            cur_clean[mk_str] = cur_int
            prev_int = max(0, int(prev_bucket.get(mk_str, 0)))
            if not boot_changed and cur_int < prev_int:
                regressions.append(
                    {
                        "at": ts_iso,
                        "boot_id": boot_id,
                        "field": field_name,
                        "key": k_str,
                        "metric": mk_str,
                        "prev": prev_int,
                        "current": cur_int,
                        "reason": "counter_regressed_same_boot",
                    }
                )
                delta = 0
            else:
                delta = cur_int if boot_changed else max(0, cur_int - prev_int)
            acc_bucket[mk_str] = int(acc_bucket.get(mk_str, 0)) + delta
        if not boot_changed:
            for mk_prev, pv in prev_bucket.items():
                if mk_prev not in cur_clean and int(pv or 0) > 0:
                    regressions.append(
                        {
                            "at": ts_iso,
                            "boot_id": boot_id,
                            "field": field_name,
                            "key": k_str,
                            "metric": str(mk_prev),
                            "prev": int(pv),
                            "current": 0,
                            "reason": "metric_disappeared_same_boot",
                        }
                    )
        next_raw[k_str] = cur_clean
    return next_raw, regressions


def _accumulate_nested_counter_map(
    accumulated: dict[str, dict[str, int]],
    prev_raw: dict[str, dict[str, int]],
    curr_raw: dict[str, Any],
    *,
    boot_changed: bool,
) -> dict[str, dict[str, int]]:
    """Compute restart-aware monotonic deltas (`cur - prev` on same boot_id, `cur` on boot_id change)."""
    next_raw, _regressions = _accumulate_nested_counter_map_checked(
        accumulated,
        prev_raw,
        curr_raw,
        boot_changed=boot_changed,
    )
    return next_raw


def _is_valid_metrics_health(
    http_status: int | None,
    health: dict[str, Any] | None,
    required_counter_fields: tuple[str, ...],
) -> bool:
    """Return True iff health is HTTP 200, `ok=True`, non-conflict, non-empty `boot_id`, `draining is False`, and all required counter dicts."""
    if http_status != 200 or not isinstance(health, dict):
        return False
    if health.get("ok") is not True:
        return False
    if str(health.get("status") or "").strip().lower() == "cutover_mode_conflict":
        return False
    if str(health.get("bridge_mcp_mode") or "").strip().lower() == "conflict":
        return False
    if str(health.get("cutover_state") or "").strip().lower() == "cutover_mode_conflict":
        return False
    raw_boot = health.get("boot_id")
    if not isinstance(raw_boot, str) or not raw_boot.strip():
        return False
    if health.get("draining") is not False:
        return False
    for field_name in required_counter_fields:
        if not isinstance(health.get(field_name), dict):
            return False
    return True


def record_public_stdio_sample(
    path: Path,
    source_id: str,
    *,
    ok: bool,
    timed_out: bool = False,
    error_code: str = "",
    boot_id: str | None = None,
    now: datetime | None = None,
    kind: str = "real",
) -> dict[str, Any]:
    """Atomically increment persisted public stdio counters (`dalton_sec`, `dalton_macro`).

    Delegates to `src.dalton.public_stdio_metrics.record_public_stdio_call` so real tool calls
    (`kind="real"` -> `sources`) and data-map probes (`kind="probe"` -> `probes`) stay strictly separated.
    """
    metrics_mod = _import_public_stdio_metrics()

    doc = metrics_mod.record_public_stdio_call(
        source_id,
        ok=ok,
        timed_out=timed_out,
        error_code=error_code,
        kind=kind,
        path=path,
        boot_id=boot_id,
        now=now,
    )
    return doc if isinstance(doc, dict) else {}


def _load_public_stdio_metrics_file(path: Path | None) -> dict[str, Any] | None:
    metrics_mod = _import_public_stdio_metrics()

    sources, _probes = metrics_mod.load_public_stdio_metrics_document(path)
    return sources


def _load_public_stdio_metrics_and_probes(
    path: Path | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    metrics_mod = _import_public_stdio_metrics()

    return metrics_mod.load_public_stdio_metrics_document(path)


def _is_legacy_zero_seeded_bucket(entry: dict[str, Any]) -> bool:
    """Identify pre-upgrade Step-1 zero-seeded placeholder buckets.

    Step-1 persisted placeholder buckets had ``baseline_established=True`` without
    the ``seeded_only`` flag, and had zeroed counters with no ``last_boot_id``,
    ``last_workers``, ``last_sample_at``, ``last_ok_at``, or ``last_status``.
    Treat them as unbaselined placeholders on first real read after upgrade so
    historical buckets missing ``first_sample_at`` establish a baseline instead
    of backfilling historical totals into the short observation window.
    """
    if "seeded_only" in entry:
        return bool(entry.get("seeded_only"))
    if not entry.get("baseline_established"):
        return False
    if entry.get("last_boot_id") or entry.get("last_workers"):
        return False
    if (
        entry.get("last_sample_at") is not None
        or entry.get("last_ok_at") is not None
        or entry.get("last_status") is not None
    ):
        return False
    for field in ("last_raw", "accumulated"):
        vals = entry.get(field)
        if isinstance(vals, dict) and any(
            isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
            for v in vals.values()
        ):
            return False
    return True


def _accumulate_public_stdio_section(
    section_state: dict[str, Any],
    raw_section: dict[str, Any],
    *,
    seed_known_sources: bool = False,
    t_metrics_live_dt: datetime | None = None,
    just_went_live: bool = False,
) -> None:
    """Update a tracked public stdio state section (`public_stdio_sources` or `public_stdio_probes`)."""
    metrics_mod = _import_public_stdio_metrics()

    keys_to_process: list[str] = list(raw_section.keys())
    if seed_known_sources:
        for known in sorted(metrics_mod.PUBLIC_STDIO_SOURCES):
            if known not in raw_section and known not in section_state:
                section_state[known] = {
                    "baseline_established": True,
                    "seeded_only": True,
                    "last_boot_id": None,
                    "boot_changes": 0,
                    "last_raw": {"requests": 0, "ok": 0, "failures": 0, "timeouts": 0},
                    "last_workers": {},
                    "accumulated": {"requests": 0, "ok": 0, "failures": 0, "timeouts": 0},
                    "last_ok_at": None,
                    "last_status": None,
                    "last_error_code": None,
                    "last_sample_at": None,
                }
    for src_id in keys_to_process:
        raw_src = raw_section.get(src_id)
        if not isinstance(raw_src, dict):
            continue
        src_key = str(src_id).strip()
        if not src_key:
            continue
        entry = section_state.setdefault(
            src_key,
            {
                "baseline_established": False,
                "seeded_only": False,
                "last_boot_id": None,
                "boot_changes": 0,
                "last_raw": {},
                "last_workers": {},
                "accumulated": {"requests": 0, "ok": 0, "failures": 0, "timeouts": 0},
                "last_ok_at": None,
                "last_status": None,
                "last_error_code": None,
                "last_sample_at": None,
            },
        )
        was_seeded_only = _is_legacy_zero_seeded_bucket(entry)
        if "baseline_established" in entry:
            was_baselined = bool(entry.get("baseline_established")) and not was_seeded_only
        else:
            was_baselined = bool(
                entry.get("last_boot_id") or entry.get("last_raw") or entry.get("last_workers")
            )
        # If the source bucket was first created AT/AFTER `t_metrics_live` (and we are past the
        # opening baseline tick), every sample in `raw_src` happened inside the live observation
        # window, so accumulate from a zero baseline rather than swallowing the first real call.
        # Legacy buckets missing `first_sample_at` (or marked `first_sample_at_unknown`) MUST
        # only establish a baseline on first read so historical calls are never backfilled.
        started_in_window = False
        if (
            not was_baselined
            and not just_went_live
            and t_metrics_live_dt is not None
            and not bool(raw_src.get("first_sample_at_unknown"))
        ):
            first_dt = _parse_iso_utc(raw_src.get("first_sample_at"))
            if first_dt is not None and first_dt >= t_metrics_live_dt:
                started_in_window = True
        should_accumulate = was_baselined or started_in_window
        cur_series = str(raw_src.get("series_id") or raw_src.get("boot_id") or "").strip() or None
        prev_series = entry.get("last_boot_id")
        series_changed = bool(was_baselined and cur_series and prev_series and cur_series != prev_series)
        if series_changed:
            entry["boot_changes"] = int(entry.get("boot_changes", 0)) + 1
        if cur_series:
            entry["last_boot_id"] = cur_series
        raw_workers = raw_src.get("workers")
        acc_src = entry.setdefault("accumulated", {"requests": 0, "ok": 0, "failures": 0, "timeouts": 0})
        if isinstance(raw_workers, dict) and raw_workers:
            prev_workers = {} if (series_changed or started_in_window) else (entry.get("last_workers") or {})
            next_workers: dict[str, dict[str, int]] = {}
            for wid, w_raw in raw_workers.items():
                if not isinstance(w_raw, dict):
                    continue
                wid_s = str(wid)
                prev_w = prev_workers.get(wid_s) if isinstance(prev_workers.get(wid_s), dict) else {}
                cur_w: dict[str, int] = {}
                for m_key in ("requests", "ok", "failures", "timeouts"):
                    m_val = w_raw.get(m_key, 0)
                    cur_int = max(0, int(m_val)) if isinstance(m_val, (int, float)) and not isinstance(m_val, bool) else 0
                    cur_w[m_key] = cur_int
                    if should_accumulate:
                        prev_int = max(0, int(prev_w.get(m_key, 0)))
                        delta = cur_int if cur_int < prev_int else (cur_int - prev_int)
                        acc_src[m_key] = int(acc_src.get(m_key, 0)) + delta
                next_workers[wid_s] = cur_w
            entry["last_workers"] = next_workers
            entry["last_raw"] = {
                m_key: sum(w.get(m_key, 0) for w in next_workers.values())
                for m_key in ("requests", "ok", "failures", "timeouts")
            }
        else:
            prev_raw = {} if (series_changed or started_in_window) else (entry.get("last_raw") or {})
            next_raw: dict[str, int] = {}
            for m_key in ("requests", "ok", "failures", "timeouts"):
                m_val = raw_src.get(m_key, 0)
                cur_int = max(0, int(m_val)) if isinstance(m_val, (int, float)) and not isinstance(m_val, bool) else 0
                next_raw[m_key] = cur_int
                if should_accumulate:
                    prev_int = max(0, int(prev_raw.get(m_key, 0)))
                    delta = cur_int if (series_changed or cur_int < prev_int) else (cur_int - prev_int)
                    acc_src[m_key] = int(acc_src.get(m_key, 0)) + delta
            entry["last_raw"] = next_raw
        entry["baseline_established"] = True
        entry["seeded_only"] = False
        if raw_src.get("last_ok_at"):
            entry["last_ok_at"] = raw_src.get("last_ok_at")
        if raw_src.get("last_status") is not None:
            entry["last_status"] = raw_src.get("last_status")
        entry["last_error_code"] = raw_src.get("last_error_code")
        if raw_src.get("last_sample_at"):
            entry["last_sample_at"] = raw_src.get("last_sample_at")


def update_short_observation_state(
    state: dict[str, Any] | None,
    *,
    research_host_status: int | None,
    research_host_health: dict[str, Any] | None,
    legacy_bridge_status: int | None,
    legacy_bridge_health: dict[str, Any] | None,
    research_host_error_reason: str | None = None,
    public_stdio_metrics: dict[str, Any] | None = None,
    public_stdio_probes: dict[str, Any] | None = None,
    public_stdio_unobservable_reason: str | None = None,
    now: datetime | None = None,
    max_gap_seconds: float = SHORT_OBS_MAX_GAP_SECONDS,
) -> dict[str, Any]:
    """Advance short-observation persisted metrics by one sample (`boot_id`-aware, §6.5 (1) #1).

    Timing (`t_metrics_live`, `effective_observation_seconds`) starts ONLY once BOTH `:8951`
    and `:8960` report HTTP 200 with non-empty `boot_id`, required metric counter maps, and
    `draining == False`.
    """
    ts = (now or datetime.now(UTC)).astimezone(UTC)
    ts_iso = ts.isoformat()
    ts_epoch = ts.timestamp()

    out: dict[str, Any] = (
        json.loads(json.dumps(state))
        if isinstance(state, dict) and state.get("schema_version") == SHORT_OBS_SCHEMA_VERSION
        else {
            "schema_version": SHORT_OBS_SCHEMA_VERSION,
            "t_metrics_live": None,
            "last_sample_at": None,
            "last_sample_epoch": None,
            "last_sample_valid": False,
            "total_samples": 0,
            "pre_live_samples": 0,
            "effective_observation_seconds": 0.0,
            "unobserved_seconds": 0.0,
            "unobserved_windows": [],
            "services": {},
            "public_stdio_baseline_established": False,
            "public_stdio_observable": True,
            "public_stdio_unobservable_reason": None,
            "public_stdio_sources": {},
            "public_stdio_probes": {},
            "guidepoint": {
                "first_refresh_success_count": None,
                "latest_refresh_success_count": 0,
                "refresh_success_delta": 0,
                "first_post_refresh_search_ok_count": None,
                "latest_post_refresh_search_ok_count": 0,
                "post_refresh_search_ok_delta": 0,
                "refresh_error_count": 0,
                "last_refresh_at": None,
                "owner_lock_held": None,
                "standby": None,
                "tmp_files_count": 0,
                "owner_lock_violation_samples": 0,
            },
            "alphaengine": {
                "legacy_owner_lock_held": None,
                "research_host_owner_lock_held": None,
                "research_host_standby": None,
            },
        }
    )

    rh_live = _is_valid_metrics_health(
        research_host_status,
        research_host_health,
        _RESEARCH_HOST_REQUIRED_COUNTER_FIELDS,
    )
    lb_live = _is_valid_metrics_health(
        legacy_bridge_status,
        legacy_bridge_health,
        _LEGACY_BRIDGE_REQUIRED_COUNTER_FIELDS,
    )
    both_live = rh_live and lb_live

    was_live = out.get("t_metrics_live") is not None
    prev_sample_at_before = out.get("last_sample_at")
    just_went_live = False
    if not was_live:
        if both_live:
            out["t_metrics_live"] = ts_iso
            out["last_sample_at"] = ts_iso
            out["last_sample_epoch"] = ts_epoch
            out["last_sample_valid"] = True
            just_went_live = True
        else:
            out["pre_live_samples"] = int(out.get("pre_live_samples", 0)) + 1
            out["last_sample_valid"] = False
    else:
        prev_epoch = out.get("last_sample_epoch")
        prev_valid = out.get("last_sample_valid", True) is True
        if isinstance(prev_epoch, (int, float)):
            gap_s = max(0.0, ts_epoch - float(prev_epoch))
            if gap_s > float(max_gap_seconds) or not both_live or not prev_valid:
                out["unobserved_seconds"] = round(float(out.get("unobserved_seconds", 0.0)) + gap_s, 3)
                windows = list(out.get("unobserved_windows") or [])
                if gap_s > float(max_gap_seconds):
                    reason = "gap_exceeded"
                elif not both_live:
                    clean_rh_reason = (
                        str(research_host_error_reason).strip()
                        if (not rh_live and research_host_error_reason)
                        else ""
                    )
                    reason = f"service_not_live:{clean_rh_reason}" if clean_rh_reason else "service_not_live"
                else:
                    reason = "recovered_from_invalid_sample"
                windows.append(
                    {
                        "start": out.get("last_sample_at"),
                        "end": ts_iso,
                        "duration_seconds": round(gap_s, 3),
                        "reason": reason,
                    }
                )
                out["unobserved_windows"] = windows[-200:]
            else:
                out["effective_observation_seconds"] = round(
                    float(out.get("effective_observation_seconds", 0.0)) + gap_s, 3
                )
        out["last_sample_at"] = ts_iso
        out["last_sample_epoch"] = ts_epoch
        out["last_sample_valid"] = bool(both_live)
    out["total_samples"] = int(out.get("total_samples", 0)) + 1

    is_live_now = out.get("t_metrics_live") is not None
    services = out.setdefault("services", {})

    def _snapshot_counter_map(cur_map: dict[str, Any]) -> dict[str, dict[str, int]]:
        snap: dict[str, dict[str, int]] = {}
        for k, raw_bucket in cur_map.items():
            if not isinstance(raw_bucket, dict):
                continue
            clean_b: dict[str, int] = {}
            for mk, mv in raw_bucket.items():
                if isinstance(mv, (int, float)) and not isinstance(mv, bool):
                    clean_b[str(mk)] = max(0, int(mv))
            snap[str(k)] = clean_b
        return snap

    def _update_service(
        svc_key: str,
        http_status: int | None,
        health: dict[str, Any] | None,
        counter_fields: tuple[str, ...],
        *,
        svc_valid: bool,
        unlive_reason: str | None = None,
    ) -> None:
        svc = services.setdefault(
            svc_key,
            {
                "last_boot_id": None,
                "boot_changes": 0,
                "reconciled_boot_changes": 0,
                "unreconciled_boot_change_count": 0,
                "unreconciled_boot_changes": [],
                "counter_regressions": [],
                "http_200_samples": 0,
                "non_200_samples": 0,
                "draining_true_samples": 0,
                "forwarding_persist_failure_samples": 0,
                "last_http_status": None,
                "last_error_reason": None,
                "last_draining": None,
                "last_forwarding_persisted": None,
                "last_raw_counters": {},
                "last_cumulative_counters": {},
                "accumulated": {},
            },
        )
        svc.setdefault("reconciled_boot_changes", 0)
        svc.setdefault("unreconciled_boot_change_count", 0)
        svc.setdefault("unreconciled_boot_changes", [])
        svc.setdefault("counter_regressions", [])
        svc.setdefault("forwarding_persist_failure_samples", 0)
        svc.setdefault("last_error_reason", None)
        svc.setdefault("last_forwarding_persisted", None)
        svc.setdefault("last_cumulative_counters", {})
        svc["last_http_status"] = http_status
        svc["last_error_reason"] = (
            None
            if svc_valid
            else ((str(unlive_reason).strip() or None) if unlive_reason else None)
        )
        if http_status == 200 and isinstance(health, dict):
            svc["http_200_samples"] = int(svc.get("http_200_samples", 0)) + 1
            raw_draining = health.get("draining")
            draining = raw_draining is True
            svc["last_draining"] = raw_draining if isinstance(raw_draining, bool) else None
            if draining:
                svc["draining_true_samples"] = int(svc.get("draining_true_samples", 0)) + 1
            prev_persisted = svc.get("last_forwarding_persisted")
            has_persisted_flag = "forwarding_metrics_persisted" in health
            cur_persisted = (
                health.get("forwarding_metrics_persisted")
                if has_persisted_flag and isinstance(health.get("forwarding_metrics_persisted"), bool)
                else None
            )
            if has_persisted_flag:
                svc["last_forwarding_persisted"] = cur_persisted
            if not is_live_now:
                # Never accumulate counters before t_metrics_live baseline is established.
                return
            cur_boot = str(health.get("boot_id") or "").strip() or None
            raw_cum = health.get("forwarding_counters_cumulative")
            if just_went_live:
                # Establish baseline snapshot at t_metrics_live without counting pre-baseline traffic.
                if cur_boot:
                    svc["last_boot_id"] = cur_boot
                last_raw = svc.setdefault("last_raw_counters", {})
                for field_name in counter_fields:
                    cur_map = health.get(field_name)
                    if isinstance(cur_map, dict):
                        last_raw[field_name] = _snapshot_counter_map(cur_map)
                if isinstance(raw_cum, dict):
                    last_cum = svc.setdefault("last_cumulative_counters", {})
                    for field_name in counter_fields:
                        cm = raw_cum.get(field_name)
                        if isinstance(cm, dict):
                            last_cum[field_name] = _snapshot_counter_map(cm)
                return
            if not svc_valid:
                return
            if cur_persisted is False:
                svc["forwarding_persist_failure_samples"] = (
                    int(svc.get("forwarding_persist_failure_samples", 0)) + 1
                )
            prev_boot = svc.get("last_boot_id")
            boot_changed = bool(cur_boot and prev_boot and cur_boot != prev_boot)
            prev_boot_final_maps: dict[str, Any] = {}
            has_prev_final_maps = False
            if boot_changed:
                svc["boot_changes"] = int(svc.get("boot_changes", 0)) + 1
                prev_final_obj = health.get("previous_boot_final_counters")
                prev_boot_matches = (
                    isinstance(prev_final_obj, dict)
                    and str(prev_final_obj.get("boot_id") or "").strip() == str(prev_boot)
                )
                prev_fields_present = prev_boot_matches and all(
                    isinstance(prev_final_obj.get(fn), dict) for fn in counter_fields
                )
                if prev_fields_present:
                    has_prev_final_maps = True
                    for fn in counter_fields:
                        prev_boot_final_maps[fn] = prev_final_obj.get(fn)
                prev_clean_shutdown = (
                    isinstance(prev_final_obj, dict)
                    and prev_final_obj.get("clean_shutdown") is True
                )
                reconciled_this_boot = (
                    has_prev_final_maps
                    and prev_clean_shutdown
                    and (prev_persisted is not False)
                )
                if reconciled_this_boot:
                    svc["reconciled_boot_changes"] = int(svc.get("reconciled_boot_changes", 0)) + 1
                else:
                    svc["unreconciled_boot_change_count"] = (
                        int(svc.get("unreconciled_boot_change_count", 0)) + 1
                    )
                    unrec_list = list(svc.get("unreconciled_boot_changes") or [])
                    prev_reported = (
                        str(prev_final_obj.get("boot_id") or "").strip()
                        if isinstance(prev_final_obj, dict)
                        else None
                    )
                    if not isinstance(prev_final_obj, dict):
                        reason = "missing_previous_boot_final_counters"
                    elif not prev_boot_matches:
                        reason = f"previous_boot_id_mismatch(expected={prev_boot}, got={prev_reported})"
                    elif not prev_fields_present:
                        reason = "incomplete_previous_boot_final_counters"
                    elif prev_persisted is False:
                        reason = "previous_boot_forwarding_metrics_persist_failed"
                    else:
                        reason = "unclean_bridge_shutdown_cannot_prove_zero"
                    unrec_list.append(
                        {
                            "start": prev_sample_at_before,
                            "end": ts_iso,
                            "prev_boot_id": prev_boot,
                            "cur_boot_id": cur_boot,
                            "reason": reason,
                        }
                    )
                    svc["unreconciled_boot_changes"] = unrec_list[-200:]
            if cur_boot:
                svc["last_boot_id"] = cur_boot
            acc = svc.setdefault("accumulated", {})
            last_raw = svc.setdefault("last_raw_counters", {})
            last_cum = svc.setdefault("last_cumulative_counters", {})
            new_regs: list[dict[str, Any]] = []
            for field_name in counter_fields:
                cur_map = health.get(field_name)
                if isinstance(cur_map, dict):
                    before_acc_snap = _snapshot_counter_map(acc.get(field_name, {}))
                    next_raw, field_regs = _accumulate_nested_counter_map_checked(
                        acc.setdefault(field_name, {}),
                        last_raw.get(field_name, {}),
                        cur_map,
                        boot_changed=boot_changed,
                        prev_boot_final_raw=(
                            prev_boot_final_maps.get(field_name) if has_prev_final_maps else None
                        ),
                        field_name=field_name,
                        ts_iso=ts_iso,
                        boot_id=cur_boot,
                    )
                    last_raw[field_name] = next_raw
                    new_regs.extend(field_regs)
                    # Cross-check against persisted cumulative ledger if present
                    if isinstance(raw_cum, dict) and isinstance(raw_cum.get(field_name), dict):
                        cur_cum_map = _snapshot_counter_map(raw_cum.get(field_name))
                        prev_cum_map = (
                            last_cum.get(field_name)
                            if isinstance(last_cum.get(field_name), dict)
                            else None
                        )
                        if prev_cum_map is not None:
                            acc_field = acc.setdefault(field_name, {})
                            for ck in sorted(set(cur_cum_map.keys()) | set(prev_cum_map.keys())):
                                cur_cb = cur_cum_map.get(ck, {})
                                prev_cb = prev_cum_map.get(ck, {})
                                for cmk in sorted(set(cur_cb.keys()) | set(prev_cb.keys())):
                                    c_val = int(cur_cb.get(cmk, 0))
                                    p_val = int(prev_cb.get(cmk, 0))
                                    if c_val < p_val:
                                        new_regs.append(
                                            {
                                                "at": ts_iso,
                                                "boot_id": cur_boot,
                                                "field": f"cumulative.{field_name}",
                                                "key": ck,
                                                "metric": cmk,
                                                "prev": p_val,
                                                "current": c_val,
                                                "reason": "cumulative_counter_regressed",
                                            }
                                        )
                                    else:
                                        cum_delta = c_val - p_val
                                        before_val = int((before_acc_snap.get(ck) or {}).get(cmk, 0))
                                        after_val = int((acc_field.get(ck) or {}).get(cmk, 0))
                                        if after_val - before_val < cum_delta:
                                            acc_field.setdefault(ck, {})[cmk] = before_val + cum_delta
                        last_cum[field_name] = cur_cum_map
            if new_regs:
                reg_list = list(svc.get("counter_regressions") or [])
                reg_list.extend(new_regs)
                svc["counter_regressions"] = reg_list[-200:]
        else:
            svc["non_200_samples"] = int(svc.get("non_200_samples", 0)) + 1

    _update_service(
        "research_host_8951",
        research_host_status,
        research_host_health,
        _RESEARCH_HOST_REQUIRED_COUNTER_FIELDS,
        svc_valid=rh_live,
        unlive_reason=research_host_error_reason,
    )
    _update_service(
        "legacy_bridge_8960",
        legacy_bridge_status,
        legacy_bridge_health,
        _LEGACY_BRIDGE_REQUIRED_COUNTER_FIELDS,
        svc_valid=lb_live,
    )

    # Public stdio sources (`dalton_sec`, `dalton_macro`) REAL tool-call sampling.
    # Accumulate ONLY once t_metrics_live is established AND each source has established its own baseline;
    # if the public stdio file is unreadable when observation opens, its first valid reading ONLY
    # establishes the baseline without counting pre-existing historical totals into the observation window.
    # Data-map probes are recorded separately under `public_stdio_probes` and NEVER inflate real samples.
    t_metrics_live_dt = _parse_iso_utc(out.get("t_metrics_live"))
    stdio_state = out.setdefault("public_stdio_sources", {})
    if isinstance(public_stdio_metrics, dict):
        out["public_stdio_observable"] = True
        out["public_stdio_unobservable_reason"] = None
        if is_live_now:
            _accumulate_public_stdio_section(
                stdio_state,
                public_stdio_metrics,
                seed_known_sources=True,
                t_metrics_live_dt=t_metrics_live_dt,
                just_went_live=just_went_live,
            )
    else:
        out["public_stdio_observable"] = False
        out["public_stdio_unobservable_reason"] = (
            str(public_stdio_unobservable_reason).strip()
            if public_stdio_unobservable_reason
            else "unreadable"
        )
    out["public_stdio_baseline_established"] = any(
        isinstance(e, dict) and bool(e.get("baseline_established"))
        for e in stdio_state.values()
    )
    probes_state = out.setdefault("public_stdio_probes", {})
    if is_live_now and isinstance(public_stdio_probes, dict):
        _accumulate_public_stdio_section(
            probes_state,
            public_stdio_probes,
            seed_known_sources=False,
            t_metrics_live_dt=t_metrics_live_dt,
            just_went_live=just_went_live,
        )

    # Guidepoint persisted refresh metrics from `:8951/healthz` -> `probes.guidepoint` (only after baseline opens)
    if is_live_now and rh_live and isinstance(research_host_health, dict):
        probes = research_host_health.get("probes") if isinstance(research_host_health.get("probes"), dict) else {}
        gp_probe = probes.get("guidepoint")
        if isinstance(gp_probe, dict):
            gp_state = out.setdefault("guidepoint", {})
            ref_ok = max(0, int(gp_probe.get("refresh_success_count", 0) or 0))
            post_ok = max(0, int(gp_probe.get("post_refresh_search_ok_count", 0) or 0))
            ref_err = max(0, int(gp_probe.get("refresh_error_count", 0) or 0))
            if gp_state.get("first_refresh_success_count") is None:
                gp_state["first_refresh_success_count"] = ref_ok
            if gp_state.get("first_post_refresh_search_ok_count") is None:
                gp_state["first_post_refresh_search_ok_count"] = post_ok
            gp_state["latest_refresh_success_count"] = ref_ok
            gp_state["refresh_success_delta"] = max(
                0, ref_ok - int(gp_state["first_refresh_success_count"] or 0)
            )
            gp_state["latest_post_refresh_search_ok_count"] = post_ok
            gp_state["post_refresh_search_ok_delta"] = max(
                0, post_ok - int(gp_state["first_post_refresh_search_ok_count"] or 0)
            )
            gp_state["refresh_error_count"] = ref_err
            gp_state["last_refresh_at"] = gp_probe.get("last_refresh_at")
            gp_state["owner_lock_held"] = bool(gp_probe.get("owner_lock_held", False))
            gp_state["standby"] = bool(gp_probe.get("standby", True))
            gp_state["tmp_files_count"] = max(0, int(gp_probe.get("tmp_files_count", 0) or 0))
            if not gp_state["owner_lock_held"] or gp_state["standby"]:
                gp_state["owner_lock_violation_samples"] = (
                    int(gp_state.get("owner_lock_violation_samples", 0)) + 1
                )

        ae_probe = probes.get("alphaengine")
        if isinstance(ae_probe, dict):
            ae_state = out.setdefault("alphaengine", {})
            ae_state["research_host_owner_lock_held"] = bool(ae_probe.get("owner_lock_held", False))
            ae_state["research_host_standby"] = bool(ae_probe.get("standby", True))

    if legacy_bridge_status == 200 and isinstance(legacy_bridge_health, dict):
        ae_legacy = legacy_bridge_health.get("alphaengine")
        if isinstance(ae_legacy, dict):
            ae_state = out.setdefault("alphaengine", {})
            ae_state["legacy_owner_lock_held"] = bool(ae_legacy.get("owner_lock_held", False))

    return out


def sample_short_observation_metrics(
    output_path: Path,
    *,
    research_host_health_url: str = DEFAULT_RESEARCH_HOST_HEALTH_URL,
    legacy_bridge_health_url: str = DEFAULT_LEGACY_BRIDGE_HEALTH_URL,
    public_stdio_metrics_path: Path | None = None,
    public_stdio_metrics: dict[str, Any] | None = None,
    now: datetime | None = None,
    max_gap_seconds: float = SHORT_OBS_MAX_GAP_SECONDS,
    fetcher: Callable[[str], tuple[int | None, dict[str, Any] | None]] | None = None,
) -> dict[str, Any]:
    """Sample `:8951/admin/health`, `:8960/healthz`, and public stdio metrics and atomically persist `short_observation_metrics.json`."""
    prev_state: dict[str, Any] | None = None
    if output_path.is_file():
        try:
            loaded = json.loads(output_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prev_state = loaded
        except (OSError, ValueError):
            prev_state = None
    if fetcher is not None:
        rh_status, rh_health = fetcher(research_host_health_url)
        rh_error_reason: str | None = None
        lb_status, lb_health = fetcher(legacy_bridge_health_url)
    else:
        rh_status, rh_health, rh_error_reason = _fetch_research_host_health_json(
            research_host_health_url,
        )
        lb_status, lb_health = _fetch_health_json(legacy_bridge_health_url)
    stdio_unobservable_reason: str | None = None
    if public_stdio_metrics is not None:
        eff_stdio: dict[str, Any] | None = public_stdio_metrics
        eff_probes: dict[str, Any] | None = None
    else:
        if public_stdio_metrics_path is not None:
            p_stdio = Path(public_stdio_metrics_path).expanduser()
            if not p_stdio.exists():
                try:
                    _import_public_stdio_metrics().ensure_public_stdio_metrics_file(p_stdio, now=now)
                except OSError as exc:
                    stdio_unobservable_reason = f"baseline_init_failed:{type(exc).__name__}"
        if stdio_unobservable_reason is not None:
            eff_stdio, eff_probes = None, None
        else:
            eff_stdio, eff_probes = _load_public_stdio_metrics_and_probes(public_stdio_metrics_path)
    updated = update_short_observation_state(
        prev_state,
        research_host_status=rh_status,
        research_host_health=rh_health,
        legacy_bridge_status=lb_status,
        legacy_bridge_health=lb_health,
        research_host_error_reason=rh_error_reason,
        public_stdio_metrics=eff_stdio,
        public_stdio_probes=eff_probes,
        public_stdio_unobservable_reason=stdio_unobservable_reason,
        now=now,
        max_gap_seconds=max_gap_seconds,
    )
    write_ops_status_atomic(output_path, updated)
    return updated


def write_ops_status_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write ``ops_jobs_status.json`` (mode 0644) under an exclusive file lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f"{path.name}.lock")
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            tmp_path.write_text(rendered, encoding="utf-8")
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, path)
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def resolve_default_paths() -> dict[str, Path]:
    """Resolve default Everflow macOS host paths for ops status export."""
    repo_root = _repo_root_default()
    launch_agents = Path(
        os.environ.get("DALTON_LAUNCH_AGENTS_DIR", os.path.expanduser("~/Library/LaunchAgents"))
    ).expanduser()
    output_default = os.environ.get("DALTON_OPS_STATUS_FILE", "").strip()
    output_path = (
        Path(output_default).expanduser()
        if output_default
        else (repo_root / "var" / "dalton" / "ops_jobs_status.json")
    )
    return {
        "output": output_path,
        "pg_backup_plist": Path(
            os.environ.get(
                "DALTON_PG_BACKUP_PLIST_FILE",
                str(launch_agents / "com.dalton.pg-backup.plist"),
            )
        ).expanduser(),
        "pg_backup_log": Path(
            os.environ.get(
                "DALTON_PG_BACKUP_LOG_FILE",
                os.path.expanduser("~/Library/Logs/dalton-pg-backup.log"),
            )
        ).expanduser(),
        "pg_basebackup_plist": (
            _pg_basebackup_plist := Path(
                os.environ.get(
                    "DALTON_PG_BASEBACKUP_PLIST_FILE",
                    str(launch_agents / "com.dalton.pg-basebackup.plist"),
                )
            ).expanduser()
        ),
        "pg_basebackup_dir": resolve_pg_basebackup_dir(plist_file=_pg_basebackup_plist),
        "pg_basebackup_alert_state": Path(
            os.environ.get(
                "DALTON_PG_BASEBACKUP_ALERT_STATE_FILE",
                str(repo_root / "var" / "dalton" / "ops" / "pg_basebackup_alert_state.json"),
            )
        ).expanduser(),
        "watchdog_plist": Path(
            os.environ.get(
                "DALTON_BACKEND_WATCHDOG_PLIST_FILE",
                str(launch_agents / "com.dalton.backend-watchdog.plist"),
            )
        ).expanduser(),
        "watchdog_failures": Path(
            os.environ.get(
                "DALTON_WATCHDOG_FAILURES_FILE",
                os.path.expanduser("~/Backups/dalton/.watchdog_failures"),
            )
        ).expanduser(),
        "redis_diag_dir": Path(
            os.environ.get(
                "DALTON_REDIS_DIAG_DIR",
                str(repo_root / "var" / "dalton" / "ops"),
            )
        ).expanduser(),
        "redis_alert_state": Path(
            os.environ.get(
                "DALTON_REDIS_DIAG_ALERT_STATE_FILE",
                str(repo_root / "var" / "dalton" / "ops" / "redis_diag_alert_state.json"),
            )
        ).expanduser(),
        "gateway_env_file": Path(
            os.environ.get(
                "DALTON_CHANNEL_GATEWAY_ENV_FILE",
                os.path.expanduser("~/.config/dalton/channel-gateway.env"),
            )
        ).expanduser(),
        "short_observation_metrics": Path(
            os.environ.get(
                "DALTON_SHORT_OBSERVATION_METRICS_FILE",
                str(repo_root / "var" / "dalton" / "short_observation_metrics.json"),
            )
        ).expanduser(),
        "public_stdio_metrics": Path(
            os.environ.get(
                "DALTON_PUBLIC_STDIO_METRICS_FILE",
                str(repo_root / "var" / "dalton" / "public_stdio_metrics.json"),
            )
        ).expanduser(),
    }


def export_once(
    *,
    output_path: Path,
    pg_backup_log_file: Path,
    pg_backup_plist_file: Path,
    backend_watchdog_plist_file: Path,
    watchdog_failures_file: Path,
    ttl_seconds: int = DEFAULT_OPS_STATUS_TTL_SECONDS,
    now: datetime | None = None,
    launchctl_bin: str | None = None,
    uid: int | None = None,
    localtime_path: Path = Path("/etc/localtime"),
    redis_diag_dir: Path | None = None,
    redis_alert_state_file: Path | None = None,
    gateway_url: str = "",
    service_token: str = "",
    gateway_env_file: Path | None = None,
    alert_sender: Callable[[str, str], tuple[bool, int | None, str | None]] | None = None,
    short_obs_output_path: Path | None = None,
    public_stdio_metrics_path: Path | None = None,
    research_host_health_url: str = DEFAULT_RESEARCH_HOST_HEALTH_URL,
    legacy_bridge_health_url: str = DEFAULT_LEGACY_BRIDGE_HEALTH_URL,
    health_fetcher: Callable[[str], tuple[int | None, dict[str, Any] | None]] | None = None,
    pg_basebackup_dir: Path | None = None,
    pg_basebackup_plist_file: Path | None = None,
    pg_basebackup_alert_state_file: Path | None = None,
) -> dict[str, Any]:
    """Collect host ops job states and write ``ops_jobs_status.json`` atomically."""
    jobs = collect_ops_jobs(
        pg_backup_log_file=pg_backup_log_file,
        pg_backup_plist_file=pg_backup_plist_file,
        backend_watchdog_plist_file=backend_watchdog_plist_file,
        watchdog_failures_file=watchdog_failures_file,
        now=now,
        launchctl_bin=launchctl_bin,
        uid=uid,
        localtime_path=localtime_path,
        pg_basebackup_dir=pg_basebackup_dir,
        pg_basebackup_plist_file=pg_basebackup_plist_file,
    )
    for j in jobs:
        if j.get("key") == "ops-pg-basebackup":
            try:
                dispatch_pg_basebackup_alerts(
                    j,
                    state_file=pg_basebackup_alert_state_file,
                    gateway_url=gateway_url,
                    service_token=service_token,
                    gateway_env_file=gateway_env_file,
                    now=now,
                    tz=resolve_host_tzinfo(localtime_path=localtime_path, fallback_now=now),
                    sender=alert_sender,
                )
            except Exception as exc:
                logger.warning(
                    "[export_ops_status] pg_basebackup alert dispatch failed: %s",
                    type(exc).__name__,
                )
            break
    redis_diag_summary: dict[str, Any] | None = None
    if redis_diag_dir is not None and redis_diag_dir.is_dir():
        has_diag_files = (redis_diag_dir / "redis_diag_server.json").is_file() or any(
            redis_diag_dir.glob("redis_diag_worker_*.json")
        )
        if has_diag_files:
            redis_diag_summary = aggregate_redis_diagnostics(
                redis_diag_dir,
                now=now,
                prune_stale=True,
            )
            eff_gw, eff_tok = resolve_ops_alert_transport(
                gateway_url=gateway_url,
                service_token=service_token,
                gateway_env_file=gateway_env_file,
            )
            eff_state = redis_alert_state_file or (redis_diag_dir / "redis_diag_alert_state.json")
            dispatch_redis_diag_alerts(
                redis_diag_summary,
                state_file=eff_state,
                gateway_url=eff_gw,
                service_token=eff_tok,
                gateway_env_file=gateway_env_file,
                now=now,
                sender=alert_sender,
            )
    payload = build_ops_status_payload(
        jobs,
        generated_at=now,
        ttl_seconds=ttl_seconds,
        redis_diagnostics=redis_diag_summary,
    )
    write_ops_status_atomic(output_path, payload)
    if short_obs_output_path is not None:
        try:
            sample_short_observation_metrics(
                short_obs_output_path,
                research_host_health_url=research_host_health_url,
                legacy_bridge_health_url=legacy_bridge_health_url,
                public_stdio_metrics_path=public_stdio_metrics_path,
                now=now,
                fetcher=health_fetcher,
            )
        except Exception as exc:
            err_msg = (
                f"[export_ops_status] short_observation sampling failed: "
                f"{type(exc).__name__}"
            )
            logger.warning("%s", err_msg)
            try:
                sys.stderr.write(err_msg + "\n")
                sys.stderr.flush()
            except OSError:
                pass
    return payload


def build_cli_parser() -> argparse.ArgumentParser:
    defaults = resolve_default_paths()
    parser = argparse.ArgumentParser(
        description="Export macOS host launchd operational jobs status to var/dalton/ops_jobs_status.json"
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=defaults["output"],
        help="Destination path for ops_jobs_status.json",
    )
    parser.add_argument(
        "--ttl-seconds",
        type=int,
        default=int(os.environ.get("DALTON_OPS_STATUS_MAX_AGE_SECONDS", str(DEFAULT_OPS_STATUS_TTL_SECONDS))),
        help="Freshness TTL in seconds embedded in the exported status file (default: 300)",
    )
    parser.add_argument("--pg-backup-log", type=Path, default=defaults["pg_backup_log"])
    parser.add_argument("--pg-backup-plist", type=Path, default=defaults["pg_backup_plist"])
    parser.add_argument("--pg-basebackup-dir", type=Path, default=None)
    parser.add_argument("--pg-basebackup-plist", type=Path, default=defaults["pg_basebackup_plist"])
    parser.add_argument("--pg-basebackup-alert-state", type=Path, default=defaults["pg_basebackup_alert_state"])
    parser.add_argument("--watchdog-plist", type=Path, default=defaults["watchdog_plist"])
    parser.add_argument("--watchdog-failures", type=Path, default=defaults["watchdog_failures"])
    parser.add_argument("--redis-diag-dir", type=Path, default=defaults["redis_diag_dir"])
    parser.add_argument("--redis-alert-state", type=Path, default=defaults["redis_alert_state"])
    parser.add_argument("--gateway-url", type=str, default=os.environ.get("DALTON_CHANNEL_GATEWAY_URL", ""))
    parser.add_argument("--gateway-env-file", type=Path, default=defaults["gateway_env_file"])
    parser.add_argument(
        "--short-obs-output",
        type=Path,
        default=defaults["short_observation_metrics"],
        help="Destination path for short_observation_metrics.json",
    )
    parser.add_argument(
        "--public-stdio-metrics",
        type=Path,
        default=defaults["public_stdio_metrics"],
        help="Path to persisted public stdio metrics (dalton_sec, dalton_macro)",
    )
    parser.add_argument(
        "--research-host-health-url",
        type=str,
        default=os.environ.get("DALTON_RESEARCH_HOST_HEALTH_URL", DEFAULT_RESEARCH_HOST_HEALTH_URL),
    )
    parser.add_argument(
        "--legacy-bridge-health-url",
        type=str,
        default=os.environ.get("DALTON_LEGACY_BRIDGE_HEALTH_URL", DEFAULT_LEGACY_BRIDGE_HEALTH_URL),
    )
    parser.add_argument("--print-json", action="store_true", help="Also print the exported JSON to stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_cli_parser().parse_args(argv)
    eff_pg_basebackup_plist = args.pg_basebackup_plist.expanduser()
    eff_pg_basebackup_dir = resolve_pg_basebackup_dir(
        explicit_dir=args.pg_basebackup_dir,
        plist_file=eff_pg_basebackup_plist,
    )
    payload = export_once(
        output_path=args.output.expanduser(),
        pg_backup_log_file=args.pg_backup_log.expanduser(),
        pg_backup_plist_file=args.pg_backup_plist.expanduser(),
        backend_watchdog_plist_file=args.watchdog_plist.expanduser(),
        watchdog_failures_file=args.watchdog_failures.expanduser(),
        ttl_seconds=max(1, int(args.ttl_seconds)),
        redis_diag_dir=args.redis_diag_dir.expanduser(),
        redis_alert_state_file=args.redis_alert_state.expanduser(),
        gateway_url=str(args.gateway_url or "").strip(),
        gateway_env_file=args.gateway_env_file.expanduser(),
        short_obs_output_path=args.short_obs_output.expanduser(),
        public_stdio_metrics_path=args.public_stdio_metrics.expanduser(),
        research_host_health_url=str(args.research_host_health_url or "").strip(),
        legacy_bridge_health_url=str(args.legacy_bridge_health_url or "").strip(),
        pg_basebackup_dir=eff_pg_basebackup_dir,
        pg_basebackup_plist_file=eff_pg_basebackup_plist,
        pg_basebackup_alert_state_file=args.pg_basebackup_alert_state.expanduser(),
    )
    if args.print_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
