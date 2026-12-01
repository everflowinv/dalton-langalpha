"""Real-call and probe metrics persistence for public stdio MCP sources (`dalton_sec`, `dalton_macro`).

Separates real agent/tool execution outcomes (`sources`) from data-map health probes
(`probes`) so short-observation gating (`scripts/dalton/ops/prod/export_ops_status.py`)
verifies real tool-call deltas (success, failure, timeout) without probe inflation.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
import fcntl
import json
import os
from pathlib import Path
from typing import Any
import uuid

PUBLIC_STDIO_SOURCES: frozenset[str] = frozenset({"dalton_sec", "dalton_macro"})

PUBLIC_STDIO_SOURCE_BY_PROBE_ID: dict[str, str] = {
    "sec_filings": "dalton_sec",
    "sec": "dalton_sec",
    "fred": "dalton_macro",
    "treasury": "dalton_macro",
}

_PROCESS_BOOT_ID: str = f"worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"
_VALID_KINDS: frozenset[str] = frozenset({"real", "probe"})


def resolve_public_stdio_metrics_path(path: Path | str | None = None) -> Path | None:
    """Resolve the shared JSON metrics file path, or None when persistence is disabled."""
    if path is not None:
        return Path(path).expanduser()
    raw_path = os.environ.get("DALTON_PUBLIC_STDIO_METRICS_FILE", "").strip()
    if raw_path:
        return Path(raw_path).expanduser()
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    repo_var = Path(__file__).resolve().parents[2] / "var" / "dalton"
    if not repo_var.is_dir():
        return None
    return repo_var / "public_stdio_metrics.json"


def _default_bucket_entry(series_id: str, worker_id: str) -> dict[str, Any]:
    return {
        "series_id": series_id,
        "boot_id": series_id,
        "last_worker_id": worker_id,
        "requests": 0,
        "ok": 0,
        "failures": 0,
        "timeouts": 0,
        "workers": {},
        "first_sample_at": None,
        "last_ok_at": None,
        "last_status": None,
        "last_error_code": None,
        "last_sample_at": None,
    }


def _bucket_has_prior_samples(bucket: Mapping[str, Any]) -> bool:
    """Return True when a counter bucket already holds historical counts or timestamps."""
    for key in ("requests", "ok", "failures", "timeouts"):
        val = bucket.get(key, 0)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and int(val) > 0:
            return True
    workers = bucket.get("workers")
    if isinstance(workers, Mapping):
        for w_entry in workers.values():
            if not isinstance(w_entry, Mapping):
                continue
            for key in ("requests", "ok", "failures", "timeouts"):
                val = w_entry.get(key, 0)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and int(val) > 0:
                    return True
    if bucket.get("last_sample_at") or bucket.get("last_ok_at"):
        return True
    return False


def _apply_sample(
    bucket: dict[str, Any],
    *,
    series_id: str,
    worker_id: str,
    ok: bool,
    timed_out: bool,
    error_code: str,
    ts_iso: str,
) -> None:
    bucket["series_id"] = series_id
    bucket["boot_id"] = series_id
    bucket["last_worker_id"] = worker_id
    if not bucket.get("first_sample_at"):
        # Only stamp `first_sample_at` on genuinely empty buckets. If a legacy/pre-existing
        # bucket already carries counts or timestamps without `first_sample_at`, leave it
        # unknown so short-observation only establishes a baseline on first read and never
        # counts pre-existing calls as in-window samples.
        if _bucket_has_prior_samples(bucket):
            bucket["first_sample_at"] = None
            bucket["first_sample_at_unknown"] = True
        else:
            bucket["first_sample_at"] = ts_iso
            bucket.pop("first_sample_at_unknown", None)
    workers = bucket.setdefault("workers", {})
    if not isinstance(workers, dict):
        workers = {}
        bucket["workers"] = workers
    w_entry = workers.setdefault(
        worker_id,
        {"requests": 0, "ok": 0, "failures": 0, "timeouts": 0},
    )
    bucket["requests"] = int(bucket.get("requests", 0)) + 1
    w_entry["requests"] = int(w_entry.get("requests", 0)) + 1
    if ok:
        bucket["ok"] = int(bucket.get("ok", 0)) + 1
        w_entry["ok"] = int(w_entry.get("ok", 0)) + 1
        bucket["last_ok_at"] = ts_iso
        bucket["last_status"] = "ok"
        bucket["last_error_code"] = None
    else:
        bucket["failures"] = int(bucket.get("failures", 0)) + 1
        w_entry["failures"] = int(w_entry.get("failures", 0)) + 1
        if timed_out:
            bucket["timeouts"] = int(bucket.get("timeouts", 0)) + 1
            w_entry["timeouts"] = int(w_entry.get("timeouts", 0)) + 1
            bucket["last_status"] = "timeout"
            bucket["last_error_code"] = str(error_code or "timeout").strip() or "timeout"
        else:
            bucket["last_status"] = "error"
            bucket["last_error_code"] = (
                str(error_code or "business_error").strip() or "business_error"
            )
    bucket["last_sample_at"] = ts_iso


def ensure_public_stdio_metrics_file(
    path: Path | str | None = None,
    *,
    now: datetime | None = None,
) -> Path | None:
    """Atomically initialize an empty v2 zero-baseline metrics file if it does not exist yet.

    Never overwrites an existing file (valid or unreadable) so historical counters are preserved
    and read-failure recovery keeps establishing a baseline without backfilling pre-window traffic.
    """
    target = resolve_public_stdio_metrics_path(path)
    if target is None:
        return None
    ts = (now or datetime.now(UTC)).astimezone(UTC)
    ts_iso = ts.isoformat()
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(f"{target.name}.lock")
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            if target.exists():
                return target
            doc: dict[str, Any] = {
                "schema_version": 2,
                "series_id": f"stdio-{uuid.uuid4().hex[:12]}",
                "created_at": ts_iso,
                "updated_at": ts_iso,
                "sources": {},
                "probes": {},
            }
            rendered = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
            tmp_path.write_text(rendered, encoding="utf-8")
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, target)
            return target
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def record_public_stdio_call(
    source_id: str,
    *,
    ok: bool,
    timed_out: bool = False,
    error_code: str = "",
    kind: str = "real",
    path: Path | str | None = None,
    boot_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Atomically record one real tool call (`sources`) or health probe (`probes`) sample.

    Real tool calls (`kind="real"`) update `doc["sources"][source_id]`.
    Data-map probes (`kind="probe"`) update `doc["probes"][source_id]` and NEVER modify `doc["sources"]`.
    """
    eff_kind = str(kind or "real").strip().lower()
    if eff_kind not in _VALID_KINDS:
        raise ValueError(f"Unsupported public stdio metric kind: {kind!r}")
    src_key = str(source_id or "").strip()
    if not src_key:
        return None
    target = resolve_public_stdio_metrics_path(path)
    if target is None:
        return None

    ts = (now or datetime.now(UTC)).astimezone(UTC)
    ts_iso = ts.isoformat()
    worker_id = str(boot_id or "").strip() or _PROCESS_BOOT_ID
    section_key = "sources" if eff_kind == "real" else "probes"

    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(f"{target.name}.lock")
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            doc: dict[str, Any] = {
                "schema_version": 2,
                "series_id": f"stdio-{uuid.uuid4().hex[:12]}",
                "created_at": ts_iso,
                "sources": {},
                "probes": {},
            }
            if target.is_file():
                try:
                    loaded = json.loads(target.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and (
                        isinstance(loaded.get("sources"), dict)
                        or isinstance(loaded.get("probes"), dict)
                    ):
                        doc = loaded
                        doc.setdefault("series_id", f"stdio-{uuid.uuid4().hex[:12]}")
                        if not isinstance(doc.get("sources"), dict):
                            doc["sources"] = {}
                        if not isinstance(doc.get("probes"), dict):
                            doc["probes"] = {}
                except (OSError, ValueError):
                    pass
            series_id = str(doc.get("series_id") or f"stdio-{uuid.uuid4().hex[:12]}")
            doc["series_id"] = series_id
            section = doc.setdefault(section_key, {})
            entry = section.setdefault(src_key, _default_bucket_entry(series_id, worker_id))
            _apply_sample(
                entry,
                series_id=series_id,
                worker_id=worker_id,
                ok=bool(ok),
                timed_out=bool(timed_out),
                error_code=error_code,
                ts_iso=ts_iso,
            )
            doc["updated_at"] = ts_iso
            rendered = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
            tmp_path.write_text(rendered, encoding="utf-8")
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, target)
            return doc
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def record_public_stdio_direct_call(
    server: str,
    *,
    ok: bool,
    timed_out: bool = False,
    error_code: str = "",
    path: Path | str | None = None,
    boot_id: str | None = None,
    now: datetime | None = None,
) -> bool:
    """Record a real direct-bound MCP tool call if `server` is a tracked public stdio source."""
    srv = str(server or "").strip()
    if srv not in PUBLIC_STDIO_SOURCES:
        return False
    try:
        record_public_stdio_call(
            srv,
            ok=ok,
            timed_out=timed_out,
            error_code=error_code,
            kind="real",
            path=path,
            boot_id=boot_id,
            now=now,
        )
        return True
    except Exception:
        return False


def record_public_stdio_trace_outcomes(
    trace: Sequence[Mapping[str, Any]] | None,
    *,
    path: Path | str | None = None,
    boot_id: str | None = None,
    now: datetime | None = None,
) -> int:
    """Record real tool-call outcomes from an in-sandbox `mcp_trace` batch (`dalton_sec`, `dalton_macro`).

    Supports normal provenance trace entries (counted as `ok=True`) and outcome-only
    failure/timeout entries (`outcome="error"` / `outcome="timeout"`).
    """
    if not isinstance(trace, Sequence) or isinstance(trace, (str, bytes)):
        return 0
    recorded = 0
    for entry in trace:
        if not isinstance(entry, Mapping):
            continue
        srv = str(entry.get("server") or "").strip()
        if srv not in PUBLIC_STDIO_SOURCES:
            continue
        outcome = str(entry.get("outcome") or "ok").strip().lower()
        err_code = str(entry.get("error_code") or "").strip()
        try:
            if outcome == "timeout":
                res = record_public_stdio_call(
                    srv,
                    ok=False,
                    timed_out=True,
                    error_code=err_code or "timeout",
                    kind="real",
                    path=path,
                    boot_id=boot_id,
                    now=now,
                )
            elif outcome == "error":
                res = record_public_stdio_call(
                    srv,
                    ok=False,
                    timed_out=False,
                    error_code=err_code or "tool_error",
                    kind="real",
                    path=path,
                    boot_id=boot_id,
                    now=now,
                )
            else:
                res = record_public_stdio_call(
                    srv,
                    ok=True,
                    timed_out=False,
                    error_code="",
                    kind="real",
                    path=path,
                    boot_id=boot_id,
                    now=now,
                )
            if res is not None:
                recorded += 1
        except Exception:
            continue
    return recorded


def load_public_stdio_metrics_document(
    path: Path | str | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Load `(sources, probes)` from `public_stdio_metrics.json`.

    Never mixes `probes` into `sources`: when `probes` exists without `sources`, `sources`
    is returned as `{}` (empty real-call map), never as `probes`.
    """
    if path is None:
        return None, None
    p = Path(path).expanduser()
    if not p.is_file():
        return None, None
    try:
        loaded = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    if not isinstance(loaded, dict):
        return None, None
    if "sources" in loaded or "probes" in loaded:
        sources = loaded.get("sources") if isinstance(loaded.get("sources"), dict) else {}
        probes = loaded.get("probes") if isinstance(loaded.get("probes"), dict) else {}
        return sources, probes
    return loaded, None


__all__ = [
    "PUBLIC_STDIO_SOURCES",
    "PUBLIC_STDIO_SOURCE_BY_PROBE_ID",
    "ensure_public_stdio_metrics_file",
    "load_public_stdio_metrics_document",
    "record_public_stdio_call",
    "record_public_stdio_direct_call",
    "record_public_stdio_trace_outcomes",
    "resolve_public_stdio_metrics_path",
]
