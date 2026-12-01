"""Shared host data-task execution helpers extracted from ``scripts/dalton/researchdata_bridge.py``.

Pure Python standard library (plus sibling ``bridge_subprocess_env.py``) so both
``scripts/dalton/researchdata_bridge.py`` and ``scripts/dalton/ops/prod/host_task_daemon.py``
share the exact same command allowlist, secret redaction, outbox staging, ``ps``/``pgid``+``lstart``
verification, BBG mirror sync, and ``--dalton-host-task-gate`` wrapper implementation without
requiring backend ``src`` imports.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import csv
from datetime import datetime, timezone
import io
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any
import uuid
import zipfile

_SCRIPTS_DALTON_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = Path(__file__).resolve().parents[4]
if str(_SCRIPTS_DALTON_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DALTON_DIR))

import bridge_subprocess_env  # noqa: E402

logger = logging.getLogger("dalton.host_runner")

BBG_HOST_JOB_KEYS = frozenset({"bbg-data-pull-asia", "bbg-data-pull-us"})
# Manifest cwd token. After an exact match the bridge/daemon runs in data_root,
# the host path of Dalton's openclaw-data copy.
HOST_DATA_COPY_CWD = "var/dalton/openclaw-data"

HOST_TASK_GATE_FLAG = "--dalton-host-task-gate"
HOST_TASK_STATE_FILENAME = ".dalton-host-runner-state.json"
HOST_TASK_FENCE_LOST_FILENAME = ".dalton-host-runner-fence-lost"
HOST_TASK_MIN_SECRET_LEN = 4
HOST_TASK_REDACTED_PLACEHOLDER = "[REDACTED]"
HOST_TASK_EXIT_TOTAL_TIMEOUT = 124
HOST_TASK_EXIT_NO_OUTPUT_TIMEOUT = 125

BBG_REQUIRED_SERIES: dict[str, tuple[int, int]] = {
    "cyc_price": (0, 1),
    "cyc_rsi14": (3, 4),
    "momentum_rsi": (6, 7),
    "qqq_vol_1m": (9, 10),
    "qqq_vol_3m": (12, 13),
    "ah_price": (15, 16),
    "ah_rsi30": (18, 19),
}
BBG_MIN_LINES = 252
BBG_FORMULA_ERROR_RE = re.compile(r"#N/A|#REF!|#DIV/0!|#VALUE!|#NAME\?", re.IGNORECASE)

# DALTON-HOOK(host-job-secrets): host outbox staging dir & strict redaction/cleanup helpers
_HOST_OUTBOX_STAGING_PREFIX = ".dalton-outbox-"
# Well past the longest host task timeout (3 h), so a directory still in use by a
# live run (or another bridge/test process sharing this user's $TMPDIR) is never touched.
_HOST_OUTBOX_STALE_AGE_S = 12 * 3600
_HOST_OUTBOX_CLEANUP_EXTRA_DIRS: tuple[str, ...] = ("/dev/shm",)


class HostCommandRejected(ValueError):
    """A non-Bloomberg host command is not that job's manifest host entry."""


def _fsync_dir(dir_path: Path) -> None:
    """Best-effort ``fsync`` on a directory after atomic ``os.replace``."""
    try:
        dir_fd = os.open(str(dir_path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass


def _host_argv_is_usable(command_argv: Any) -> bool:
    if not isinstance(command_argv, list) or not command_argv:
        return False
    for item in command_argv:
        if not isinstance(item, str) or item == "" or "\x00" in item:
            return False
    return True


def _cwd_under_ocw(cwd: Any, ocw_root: Path) -> Path:
    """Keep ``cwd`` only when it is ``ocw_root`` or a child. Anything else stays at the root."""
    root = Path(ocw_root).resolve()
    if not isinstance(cwd, str) or not cwd.strip() or "\x00" in cwd:
        return root
    candidate = Path(cwd)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve()
    except OSError:
        return root
    if resolved == root or root in resolved.parents:
        return resolved
    return root


def _load_host_job_manifest():
    """Load the data-task manifest from this checkout. Fail closed for non-BBG jobs.

    The host runner may run under the host interpreter, which lacks the backend's
    dependencies. Importing ``src.dalton`` runs its package ``__init__`` and the
    backend settings, so load ``manifest.py`` by path; it needs only yaml and
    pydantic.
    """
    import importlib.util

    module_path = _REPO_ROOT / "src" / "dalton" / "data_jobs" / "manifest.py"
    name = "_dalton_bridge_data_task_manifest"
    module = sys.modules.get(name)
    if module is None:
        spec = importlib.util.spec_from_file_location(name, module_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {module_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(name, None)
            raise
    return module.load_data_task_manifest()


def _load_host_task_config_module() -> Any | None:
    """Load stdlib-only ``src/dalton/data_jobs/task_config.py`` without requiring backend ``src``."""
    canonical = "src.dalton.data_jobs.task_config"
    existing = sys.modules.get(canonical)
    if existing is not None:
        return existing
    if "src" not in sys.modules or sys.modules["src"] is not None:
        try:
            import importlib

            return importlib.import_module(canonical)
        except ImportError:
            pass
    fallback_name = "_dalton_bridge_data_task_config"
    cached = sys.modules.get(fallback_name)
    if cached is not None:
        return cached
    import importlib.util

    module_path = _REPO_ROOT / "src" / "dalton" / "data_jobs" / "task_config.py"
    if not module_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(fallback_name, module_path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[fallback_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(fallback_name, None)
        return None
    return module


def _read_host_data_tasks_env(cfg_path: Path) -> dict[str, str]:
    task_cfg = _load_host_task_config_module()
    if task_cfg is not None:
        return task_cfg.parse_data_tasks_env_file(cfg_path)
    values: dict[str, str] = {}
    if not cfg_path.is_file():
        return values
    for raw_line in cfg_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k:
            values[k] = v
    return values


def resolve_host_run_command_spec(
    *,
    job_key: str,
    command_argv: Any,
    cwd: Any,
    data_root: Path,
    ocw_root: Path,
) -> dict[str, str | list[str]]:
    """Choose the host-run command.

    Bloomberg pulls always run ``scripts/bbg_remote_refresh.sh`` under
    ``data_root``. Every other job is accepted only when ``job_key`` is a
    ``runner: host`` manifest entry and both ``command_argv`` and ``cwd``
    equal that entry. Unknown jobs and drifted arguments raise
    ``HostCommandRejected`` and do not fall back to the Bloomberg script.
    The manifest cwd token ``var/dalton/openclaw-data`` then becomes
    ``data_root`` for the process cwd and ``OPENCLAW_WORKSPACE``.
    """
    _ = ocw_root
    root = Path(data_root)
    bbg_argv = ["bash", str(root / "scripts" / "bbg_remote_refresh.sh")]
    key = str(job_key or "").strip()
    if key in BBG_HOST_JOB_KEYS:
        return {
            "command_argv": bbg_argv,
            "cwd": str(root),
            "workspace_env": str(root),
        }
    try:
        manifest = _load_host_job_manifest()
        entry = manifest.by_job_key().get(key)
    except Exception as exc:
        raise HostCommandRejected("host manifest unavailable") from exc
    if entry is None or entry.runner != "host":
        raise HostCommandRejected(f"unknown host job: {key}")
    expected_argv = [str(item) for item in entry.command_argv]
    if not _host_argv_is_usable(command_argv) or list(command_argv) != expected_argv:
        raise HostCommandRejected("host command_argv does not match the manifest")
    expected_cwd = str(entry.cwd)
    if not isinstance(cwd, str) or cwd != expected_cwd:
        raise HostCommandRejected("host cwd does not match the manifest")
    resolved = root if expected_cwd == HOST_DATA_COPY_CWD else Path(expected_cwd)
    task_cfg = _load_host_task_config_module()
    expanded_argv: list[str] = []
    cfg_cache: dict[str, str] | None = None
    for item in expected_argv:
        m = re.fullmatch(r"\$\{(DALTON_DATA_TASK_[A-Z0-9_]+)\}", item)
        if not m:
            expanded_argv.append(item)
            continue
        env_key = m.group(1)
        val = (os.environ.get(env_key) or "").strip()
        if not val:
            if cfg_cache is None:
                cfg_override = (os.environ.get("DALTON_DATA_TASKS_CONFIG") or "").strip()
                if cfg_override:
                    mapped_host = (
                        task_cfg.resolve_data_tasks_config_host_path(
                            cfg_override,
                            host_data_root=resolved,
                        )
                        if task_cfg is not None
                        and hasattr(task_cfg, "resolve_data_tasks_config_host_path")
                        else None
                    )
                    if mapped_host is not None:
                        cfg_path = mapped_host
                    else:
                        cfg_path = Path(cfg_override)
                        if not cfg_path.is_absolute():
                            cfg_path = resolved / cfg_path
                else:
                    cfg_path = resolved / "config" / "data_tasks.env"
                cfg_cache = _read_host_data_tasks_env(cfg_path)
            val = (cfg_cache.get(env_key) or "").strip()
        if not val and task_cfg is not None and hasattr(task_cfg, "get_everflow_data_task_default"):
            val = str(task_cfg.get_everflow_data_task_default(env_key) or "").strip()
        if not val or "\x00" in val:
            raise HostCommandRejected(f"未配置 {env_key}（请设置环境变量或在 config/data_tasks.env 中配置）")
        expanded_argv.append(val)
    return {
        "command_argv": expanded_argv,
        "cwd": str(resolved),
        "workspace_env": str(resolved),
    }


# DALTON-HOOK(host-job-secrets): resolve host-task Vault secrets & manifest plain env
def _resolve_host_task_manifest_entry(job_key: str) -> Any | None:
    key = str(job_key or "").strip()
    if not key:
        return None
    try:
        manifest = _load_host_job_manifest()
        entry = manifest.by_job_key().get(key)
    except Exception:
        return None
    if entry is None or getattr(entry, "runner", None) != "host":
        return None
    return entry


def _resolve_host_task_env_from_manifest(
    job_key: str,
    *,
    requested_secrets: Any = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Filter Vault-supplied secrets against `manifest.yaml` `secret_names` and return `(accepted_secrets, plain_env)`.

    Never reads host-task secrets from bridge `os.environ`. Undeclared keys sent by a
    caller are dropped and logged (names only); missing declared keys are logged as
    warnings (names only) and do not block execution.
    """
    entry = _resolve_host_task_manifest_entry(job_key)
    declared_names: list[str] = (
        [str(s).strip() for s in getattr(entry, "secret_names", ()) if str(s).strip()]
        if entry is not None
        else []
    )
    declared_set = set(declared_names)
    plain_env: dict[str, str] = (
        {
            str(k).strip(): str(v)
            for k, v in (getattr(entry, "env", None) or {}).items()
            if str(k).strip() and v is not None
        }
        if entry is not None
        else {}
    )

    accepted_secrets: dict[str, str] = {}
    if isinstance(requested_secrets, Mapping):
        undeclared = sorted(
            str(k).strip()
            for k in requested_secrets.keys()
            if str(k).strip() and str(k).strip() not in declared_set
        )
        if undeclared:
            logger.warning(
                "Dropping undeclared host secret(s) for job_key=%s: %s",
                job_key,
                ", ".join(undeclared),
            )
        for name in declared_names:
            val = requested_secrets.get(name)
            if val is not None and str(val) != "":
                accepted_secrets[name] = str(val)

    missing = [name for name in declared_names if name not in accepted_secrets]
    if missing:
        logger.warning(
            "Host task %s starting with missing Vault secret(s): %s",
            job_key,
            ", ".join(missing),
        )
    return accepted_secrets, plain_env


def _managed_host_secret_token_values() -> tuple[str, ...]:
    """Return non-empty management tokens from `os.environ` matching `src/dalton/settings.py:managed_secret_token_values`."""
    return tuple(
        t
        for t in (
            os.environ.get("DALTON_BRIDGE_ADMIN_TOKEN", "").strip(),
            os.environ.get("DALTON_HOST_TASK_ADMIN_TOKEN", "").strip(),
            os.environ.get("INTERNAL_SERVICE_TOKEN", "").strip(),
            os.environ.get("DALTON_TRANSCRIPTION_TICKET_SECRET", "").strip(),
            os.environ.get("DALTON_TRANSCRIPTION_TOKEN", "").strip(),
        )
        if t
    )


def _redact_host_managed_tokens(text: Any) -> Any:
    """Replace management token values with `***` matching `src/dalton/settings.py:redact_managed_tokens`."""
    if not isinstance(text, str):
        return text
    for token in _managed_host_secret_token_values():
        text = text.replace(token, "***")
    return text


def _collect_host_secret_strings(value: Any, out: set[str]) -> None:
    """Recursively collect non-empty string values of length >= 4 matching `runner_wrapper._collect_secret_strings`."""
    if isinstance(value, str):
        stripped = value.strip()
        if len(stripped) >= HOST_TASK_MIN_SECRET_LEN:
            out.add(stripped)
        if len(value) >= HOST_TASK_MIN_SECRET_LEN:
            out.add(value)
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
            except Exception:
                return
            _collect_host_secret_strings(parsed, out)
    elif isinstance(value, Mapping):
        for v in value.values():
            _collect_host_secret_strings(v, out)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            _collect_host_secret_strings(item, out)


class HostSecretRedactor:
    """In-memory redactor matching `src/dalton/data_jobs/runner_wrapper.py:SecretRedactor` (§4.4.3)."""

    def __init__(self, secret_values: Any = ()) -> None:
        collected: set[str] = set()
        for raw in secret_values:
            _collect_host_secret_strings(raw, collected)
        for token in _managed_host_secret_token_values():
            if token:
                collected.add(token)
        self._patterns: tuple[str, ...] = tuple(
            sorted((s for s in collected if s), key=len, reverse=True)
        )

    @property
    def patterns(self) -> tuple[str, ...]:
        return self._patterns

    def redact_text(self, text: str) -> str:
        if not text:
            return text
        out = text
        for pattern in self._patterns:
            if pattern in out:
                out = out.replace(pattern, HOST_TASK_REDACTED_PLACEHOLDER)
        out = str(_redact_host_managed_tokens(out))
        return out

    def redact_value(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.redact_text(obj)
        if isinstance(obj, Mapping):
            return {
                (self.redact_text(k) if isinstance(k, str) else k): self.redact_value(v)
                for k, v in obj.items()
            }
        if isinstance(obj, list):
            return [self.redact_value(item) for item in obj]
        if isinstance(obj, tuple):
            return tuple(self.redact_value(item) for item in obj)
        return obj


# DALTON-HOOK(host-job-secrets): mask Vault-injected host secrets with "***" in logs/tail/outbox
class _HostTaskVaultRedactor(HostSecretRedactor):
    """Mask host-task Vault secret values with `***` before applying `HostSecretRedactor`."""

    def __init__(self, vault_secret_values: Any = ()) -> None:
        super().__init__()
        vault_collected: set[str] = set()
        for raw in vault_secret_values:
            _collect_host_secret_strings(raw, vault_collected)
        self._vault_patterns: tuple[str, ...] = tuple(
            sorted((s for s in vault_collected if s), key=len, reverse=True)
        )

    def redact_text(self, text: str) -> str:
        if not text:
            return text
        out = text
        for pattern in self._vault_patterns:
            if pattern in out:
                out = out.replace(pattern, "***")
        return super().redact_text(out)


def _cleanup_stale_host_outbox_staging_dirs(
    min_age_s: float = _HOST_OUTBOX_STALE_AGE_S,
    *,
    extra_dirs: tuple[str, ...] | None = None,
) -> int:
    """Remove leftover `.dalton-outbox-*` dirs owned by the current user under `$TMPDIR` and `/dev/shm`.

    Runs only at host runner startup recovery; age-gated because `$TMPDIR` is shared with
    any other process of the same user.
    """
    eff_extra = _HOST_OUTBOX_CLEANUP_EXTRA_DIRS if extra_dirs is None else extra_dirs
    candidates: list[Path] = []
    seen: set[str] = set()
    for raw_base in (tempfile.gettempdir(), *eff_extra):
        if not raw_base:
            continue
        norm = os.path.normpath(str(raw_base))
        if norm in seen:
            continue
        seen.add(norm)
        candidates.append(Path(norm))

    current_uid = os.getuid() if hasattr(os, "getuid") else None
    removed = 0
    for base in candidates:
        try:
            base_st = base.lstat()
        except OSError:
            continue
        if not stat.S_ISDIR(base_st.st_mode):
            continue
        try:
            with os.scandir(base) as it:
                for entry in it:
                    if not entry.name.startswith(_HOST_OUTBOX_STAGING_PREFIX):
                        continue
                    entry_path = Path(entry.path)
                    try:
                        est = entry_path.lstat()
                    except OSError:
                        continue
                    # Never follow symlinks and only touch directories owned by the current user.
                    if stat.S_ISLNK(est.st_mode) or not stat.S_ISDIR(est.st_mode):
                        continue
                    if current_uid is not None and est.st_uid != current_uid:
                        continue
                    if time.time() - est.st_mtime < min_age_s:
                        continue
                    shutil.rmtree(entry_path, ignore_errors=True)
                    removed += 1
        except OSError:
            continue
    return removed


def _create_host_outbox_staging_dir() -> Path:
    """Create a private `0700` staging directory for one host run's readable/appendable outbox."""
    shm_dir = Path("/dev/shm")
    use_shm = (
        os.name == "posix"
        and not shm_dir.is_symlink()
        and shm_dir.is_dir()
        and os.access(shm_dir, os.W_OK | os.X_OK)
    )
    if use_shm:
        staging_dir = Path(tempfile.mkdtemp(prefix=_HOST_OUTBOX_STAGING_PREFIX, dir=str(shm_dir)))
    else:
        staging_dir = Path(tempfile.mkdtemp(prefix=_HOST_OUTBOX_STAGING_PREFIX))
    os.chmod(staging_dir, 0o700)
    return staging_dir


def _finalize_host_run_outbox_file(
    staging_file: Path,
    final_outbox_path: Path,
    redactor: HostSecretRedactor,
) -> None:
    """Read `staging_file` into RAM, remove it immediately, redact strictly, and atomically write `final_outbox_path`."""
    if staging_file.is_symlink():
        try:
            staging_file.unlink()
        except OSError:
            pass
        raise RuntimeError("outbox_staging_symlink")
    if not staging_file.exists():
        return
    try:
        raw = staging_file.read_text(encoding="utf-8")
    finally:
        try:
            staging_file.unlink()
        except OSError:
            pass

    if not raw.strip():
        return

    parsed = json.loads(raw)
    scrubbed_obj = redactor.redact_value(parsed)
    scrubbed_json = json.dumps(scrubbed_obj, ensure_ascii=False, indent=2)
    vault_patterns = tuple(getattr(redactor, "_vault_patterns", ()))
    for pattern in vault_patterns:
        if pattern and pattern in scrubbed_json:
            raise RuntimeError("outbox_redaction_incomplete")

    final_outbox_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".outbox.",
        suffix=".tmp",
        dir=str(final_outbox_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(scrubbed_json)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, final_outbox_path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _normalize_lstart(val: Any) -> str:
    """Normalize a `ps -o lstart=` string by collapsing internal whitespace."""
    return " ".join(str(val or "").split())


def _list_host_processes_ps() -> list[tuple[int, int, str, str]] | None:
    """Run `ps -ww -x -o pid=,pgid=,lstart=,command=` and return `(pid, pgid, lstart, command)` tuples.

    Returns `None` if `ps` execution fails so callers treat process state as unconfirmed.
    """
    try:
        res = subprocess.run(
            ["ps", "-ww", "-x", "-o", "pid=,pgid=,lstart=,command="],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            # LC_ALL=C: lstart is locale-formatted (zh_CN prints "四 11/15 …", four
            # tokens), and the split below needs the fixed five-token C form.
            env=bridge_subprocess_env.build_nonarchive_subprocess_env(
                dict(os.environ), extra_env={"LC_ALL": "C", "LANG": "C"}
            ),
        )
        if res.returncode != 0:
            return None
        rows: list[tuple[int, int, str, str]] = []
        for line in (res.stdout or "").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            # pid, pgid, 5 tokens of lstart (dow mon dom hh:mm:ss yyyy), command
            parts = stripped.split(None, 7)
            if len(parts) < 8:
                continue
            try:
                pid = int(parts[0])
                pgid = int(parts[1])
            except ValueError:
                continue
            lstart = " ".join(parts[2:7])
            command = parts[7]
            rows.append((pid, pgid, lstart, command))
        return rows
    except Exception:
        return None


def _normalize_ps_rows(raw_rows: Any) -> list[tuple[int, int, str, str]] | None:
    """Normalize process rows from `_list_host_processes_ps` into 4-tuples `(pid, pgid, lstart, command)`."""
    if raw_rows is None:
        return None
    normalized: list[tuple[int, int, str, str]] = []
    for item in raw_rows:
        if not isinstance(item, (tuple, list)):
            continue
        if len(item) >= 4:
            normalized.append(
                (int(item[0]), int(item[1]), _normalize_lstart(item[2]), str(item[3]))
            )
        elif len(item) == 3:
            normalized.append((int(item[0]), int(item[1]), "", str(item[2])))
    return normalized


def _get_process_leader_lstart_sync(
    pgid: int,
    *,
    ps_list_fn: Any = None,
) -> str | None:
    """Look up `lstart` for the process group leader (`pid == pgid`) via `ps`."""
    list_fn = ps_list_fn or _list_host_processes_ps
    rows = _normalize_ps_rows(list_fn())
    if rows is None:
        return None
    for pid, r_pgid, lstart, _cmd in rows:
        if pid == pgid and r_pgid == pgid and lstart:
            return lstart
    return None


def _reap_pgid_zombies(pgid: int) -> None:
    """Reap any zombie child processes belonging to `pgid` in the current process."""
    if pgid <= 0:
        return
    for target in (-pgid, pgid):
        for _ in range(8):
            try:
                wpid, _ = os.waitpid(target, os.WNOHANG)
                if wpid <= 0:
                    break
            except (ChildProcessError, PermissionError, OSError):
                break


def _is_fence_lost_dalton_task_command(command: str, *, data_root: Path | None = None) -> bool:
    """Match Dalton host-task commands by Dalton markers.

    Matches ONLY `--dalton-host-task-gate` or full paths under `<data_root>/scripts/`
    (`bbg_remote_refresh.sh`, `bbg_export_to_csv.py`), never bare script names.
    """
    if HOST_TASK_GATE_FLAG in command:
        return True
    if data_root is None:
        return False
    scripts_dir = Path(data_root) / "scripts"
    return (
        str(scripts_dir / "bbg_remote_refresh.sh") in command
        or str(scripts_dir / "bbg_export_to_csv.py") in command
    )


def _scan_and_stop_fence_lost_pgids_sync(
    data_root: Path,
    *,
    active_runs: dict[int, dict[str, Any]] | None = None,
    sigterm_grace_s: float = 5.0,
    sigkill_wait_s: float = 2.0,
    ps_list_fn: Any = None,
) -> tuple[list[int], list[int], dict[int, dict[str, Any]], bool]:
    """Scan process table on `fence_lost`, merge with recorded `active_runs`, and stop/verify Dalton task groups."""
    list_fn = ps_list_fn or _list_host_processes_ps
    merged_active: dict[int, dict[str, Any]] = {}
    for raw_k, raw_v in (active_runs or {}).items():
        if isinstance(raw_v, dict):
            p_val = raw_v.get("pgid", raw_k)
            lstart_raw = raw_v.get("lstart")
            norm_lstart = _normalize_lstart(lstart_raw) if isinstance(lstart_raw, str) else None
            if isinstance(p_val, int) and not isinstance(p_val, bool) and p_val > 0:
                merged_active[int(p_val)] = {
                    "pgid": int(p_val),
                    "lstart": norm_lstart if norm_lstart else None,
                }
        elif isinstance(raw_k, int) and not isinstance(raw_k, bool) and raw_k > 0:
            merged_active[int(raw_k)] = {"pgid": int(raw_k), "lstart": None}

    rows = _normalize_ps_rows(list_fn())
    if rows is None:
        return [], sorted(merged_active.keys()), merged_active, False

    self_pid = os.getpid()
    leaders_by_pgid: dict[int, str] = {}
    for pid, r_pgid, lstart, _cmd in rows:
        if r_pgid > 0 and pid == r_pgid and pid != self_pid:
            leaders_by_pgid[r_pgid] = lstart

    scanned_pgids = sorted(
        {
            r_pgid
            for (pid, r_pgid, _lstart, cmd) in rows
            if r_pgid > 0
            and pid != self_pid
            and _is_fence_lost_dalton_task_command(cmd, data_root=data_root)
        }
    )
    for p in scanned_pgids:
        if p not in merged_active:
            merged_active[p] = {
                "pgid": p,
                "lstart": leaders_by_pgid.get(p),
            }

    if not merged_active:
        return [], [], {}, True

    stopped, remaining = _stop_and_verify_host_pgids_sync(
        merged_active,
        data_root=data_root,
        sigterm_grace_s=sigterm_grace_s,
        sigkill_wait_s=sigkill_wait_s,
        ps_list_fn=list_fn,
    )
    remaining_set = set(remaining)
    remaining_active = {
        p: info for p, info in sorted(merged_active.items()) if p in remaining_set
    }
    return stopped, remaining, remaining_active, len(remaining) == 0


def _stop_and_verify_host_pgids_sync(
    targets: Any,
    *,
    data_root: Path | None = None,
    sigterm_grace_s: float = 5.0,
    sigkill_wait_s: float = 2.0,
    ps_list_fn: Any = None,
) -> tuple[list[int], list[int]]:
    """Verify process identity via `ps -ww -x -o pid=,pgid=,lstart=,command=` and stop process groups.

    - Identity check before signaling:
      1. Group leader (`pid == pgid`) present and `lstart` matches recorded `lstart`:
         Dalton's group -> stop and confirm.
      2. Group leader present and `lstart` does not match recorded `lstart` (or no `lstart`
         was recorded and the leader command lacks Dalton markers):
         `pgid` was reused -> do NOT signal; mark stopped so caller removes stale record, and log warning.
      3. Group leader absent (`pid == pgid` not in `ps`) and group still has processes:
         ONLY if at least one member in the group has a Dalton marker (`--dalton-host-task-gate`,
         or `<data_root>/scripts/bbg_remote_refresh.sh` / `<data_root>/scripts/bbg_export_to_csv.py`)
         do we signal and wait for the entire group to exit; otherwise do NOT signal, keep unconfirmed
         (`remaining`), and log an ERROR with `pgid` and member command lines for manual intervention.
      4. Group leader absent and group has no processes:
         Already stopped.
    - Exit confirmation:
      Once signaled, as long as ANY process in `ps` still has `pgid` equal to this group
      (regardless of command line), it is not considered exited; after `sigterm_grace_s`,
      `SIGKILL` is sent to the group; only when the entire group disappears is it confirmed.
    - If `ps` fails (`None`), treats the group as unconfirmed (`remaining_pgids`).
    """
    list_fn = ps_list_fn or _list_host_processes_ps
    normalized_targets: list[tuple[int, str]] = []
    seen_pgids: set[int] = set()
    iterable_targets = targets.values() if isinstance(targets, dict) else (targets or [])
    for item in iterable_targets:
        if isinstance(item, dict):
            raw_pgid = item.get("pgid")
            raw_lstart = _normalize_lstart(item.get("lstart"))
        else:
            raw_pgid = item
            raw_lstart = ""
        if isinstance(raw_pgid, int) and not isinstance(raw_pgid, bool) and raw_pgid > 0:
            if raw_pgid not in seen_pgids:
                seen_pgids.add(raw_pgid)
                normalized_targets.append((raw_pgid, raw_lstart))

    if not normalized_targets:
        return [], []

    self_pid = os.getpid()
    stopped: list[int] = []
    remaining: list[int] = []

    for pgid, expected_lstart in normalized_targets:
        _reap_pgid_zombies(pgid)
        rows = _normalize_ps_rows(list_fn())
        if rows is None:
            remaining.append(pgid)
            continue

        group_rows = [
            (pid, r_pgid, lstart, cmd)
            for (pid, r_pgid, lstart, cmd) in rows
            if r_pgid == pgid and pid != self_pid
        ]
        if not group_rows:
            stopped.append(pgid)
            continue

        leader_rows = [
            (pid, r_pgid, lstart, cmd)
            for (pid, r_pgid, lstart, cmd) in group_rows
            if pid == pgid
        ]
        if leader_rows:
            leader_lstart, leader_cmd = leader_rows[0][2], leader_rows[0][3]
            if expected_lstart:
                if leader_lstart != expected_lstart:
                    logger.warning(
                        "Host task pgid=%s leader lstart mismatch (recorded=%r, current=%r); "
                        "skipping kill and dropping stale state entry",
                        pgid,
                        expected_lstart,
                        leader_lstart,
                    )
                    stopped.append(pgid)
                    continue
            else:
                has_dalton_marker = _is_fence_lost_dalton_task_command(
                    leader_cmd, data_root=data_root
                )
                if not has_dalton_marker:
                    logger.warning(
                        "Host task pgid=%s leader present without recorded lstart or Dalton marker (cmd=%r); "
                        "skipping kill and dropping stale state entry",
                        pgid,
                        leader_cmd,
                    )
                    stopped.append(pgid)
                    continue
        else:
            has_group_dalton_marker = any(
                _is_fence_lost_dalton_task_command(cmd, data_root=data_root)
                for (_pid, _r_pgid, _lstart, cmd) in group_rows
            )
            if not has_group_dalton_marker:
                group_cmds = [cmd for (_pid, _r_pgid, _lstart, cmd) in group_rows]
                logger.error(
                    "Host task pgid=%s leader absent and no group member has Dalton marker (commands=%r); "
                    "not signaling and keeping unconfirmed for manual intervention",
                    pgid,
                    group_cmds,
                )
                remaining.append(pgid)
                continue

        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            pass
        except OSError:
            pass

        ps_failed = False
        deadline = time.monotonic() + max(0.05, float(sigterm_grace_s))
        while time.monotonic() < deadline:
            _reap_pgid_zombies(pgid)
            cur_rows = _normalize_ps_rows(list_fn())
            if cur_rows is None:
                ps_failed = True
                break
            still_there = [
                (pid, r_pgid, lstart, cmd)
                for (pid, r_pgid, lstart, cmd) in cur_rows
                if r_pgid == pgid and pid != self_pid
            ]
            if not still_there:
                break
            time.sleep(0.05)

        if ps_failed:
            remaining.append(pgid)
            continue

        _reap_pgid_zombies(pgid)
        cur_rows = _normalize_ps_rows(list_fn())
        if cur_rows is None:
            remaining.append(pgid)
            continue

        still_there = [
            (pid, r_pgid, lstart, cmd)
            for (pid, r_pgid, lstart, cmd) in cur_rows
            if r_pgid == pgid and pid != self_pid
        ]
        if still_there:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                pass
            except OSError:
                pass

            kill_deadline = time.monotonic() + max(0.05, float(sigkill_wait_s))
            while time.monotonic() < kill_deadline:
                _reap_pgid_zombies(pgid)
                cur_rows = _normalize_ps_rows(list_fn())
                if cur_rows is None:
                    ps_failed = True
                    break
                still_there = [
                    (pid, r_pgid, lstart, cmd)
                    for (pid, r_pgid, lstart, cmd) in cur_rows
                    if r_pgid == pgid and pid != self_pid
                ]
                if not still_there:
                    break
                time.sleep(0.05)

        if ps_failed:
            remaining.append(pgid)
            continue

        _reap_pgid_zombies(pgid)
        final_rows = _normalize_ps_rows(list_fn())
        if final_rows is None:
            remaining.append(pgid)
            continue
        final_matching = [
            (pid, r_pgid, lstart, cmd)
            for (pid, r_pgid, lstart, cmd) in final_rows
            if r_pgid == pgid and pid != self_pid
        ]
        if final_matching:
            remaining.append(pgid)
        else:
            stopped.append(pgid)

    return stopped, remaining


async def _stream_and_wait_host_proc(
    *,
    proc: asyncio.subprocess.Process,
    pgid: int,
    leader_lstart: str | None = None,
    data_root: Path | None = None,
    redactor: HostSecretRedactor,
    timeout_s: float,
    no_output_timeout_s: float | None,
    sigterm_grace_s: float = 5.0,
    ps_list_fn: Any = None,
) -> tuple[int, bool, str | None, str, str]:
    """Stream and redact stdout/stderr in real time while enforcing total and no-output timeouts."""
    start_mono = time.monotonic()
    last_output_mono = start_mono
    max_secret_len = max((len(p) for p in redactor.patterns), default=0)
    tail_keep = max(0, max_secret_len - 1)
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    async def _pump(stream: asyncio.StreamReader | None, sink: list[str]) -> None:
        nonlocal last_output_mono
        if stream is None:
            return
        pending = ""
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                break
            last_output_mono = time.monotonic()
            decoded = chunk.decode("utf-8", errors="replace")
            combined = redactor.redact_text(pending + decoded)
            if tail_keep > 0 and len(combined) > tail_keep:
                flushed = combined[:-tail_keep]
                pending = combined[-tail_keep:]
                sink.append(flushed)
            elif tail_keep == 0:
                sink.append(combined)
                pending = ""
            else:
                pending = combined
        if pending:
            sink.append(redactor.redact_text(pending))

    pump_out = asyncio.create_task(_pump(proc.stdout, stdout_chunks))
    pump_err = asyncio.create_task(_pump(proc.stderr, stderr_chunks))
    wait_task = asyncio.create_task(proc.wait())

    timed_out = False
    timeout_kind: str | None = None
    try:
        while not wait_task.done():
            now = time.monotonic()
            elapsed = now - start_mono
            if elapsed >= timeout_s:
                timed_out = True
                timeout_kind = "total"
                break
            if no_output_timeout_s is not None and (now - last_output_mono) >= no_output_timeout_s:
                timed_out = True
                timeout_kind = "no_output"
                break
            remaining = timeout_s - elapsed
            if no_output_timeout_s is not None:
                remaining = min(remaining, no_output_timeout_s - (now - last_output_mono))
            sleep_step = max(0.02, min(0.25, remaining))
            done, _ = await asyncio.wait({wait_task}, timeout=sleep_step)
            if done:
                break

        if timed_out:
            await asyncio.to_thread(
                _stop_and_verify_host_pgids_sync,
                [{"pgid": pgid, "lstart": leader_lstart}],
                data_root=data_root,
                sigterm_grace_s=sigterm_grace_s,
                ps_list_fn=ps_list_fn,
            )
            try:
                await asyncio.wait_for(wait_task, timeout=2.0)
            except Exception:
                pass
    finally:
        for t in (pump_out, pump_err):
            try:
                await asyncio.wait_for(t, timeout=2.0)
            except Exception:
                t.cancel()
        if not wait_task.done():
            wait_task.cancel()

    if timed_out:
        exit_code = (
            HOST_TASK_EXIT_NO_OUTPUT_TIMEOUT
            if timeout_kind == "no_output"
            else HOST_TASK_EXIT_TOTAL_TIMEOUT
        )
    else:
        rc = proc.returncode
        exit_code = int(rc) if isinstance(rc, int) and not isinstance(rc, bool) else 1

    return (
        exit_code,
        timed_out,
        timeout_kind,
        "".join(stdout_chunks),
        "".join(stderr_chunks),
    )


def _parse_slot_utc_epoch(raw_slot: Any) -> float:
    """Parse `scheduled_slot_utc` (ISO-8601 string, datetime, or numeric epoch) into UTC epoch seconds."""
    if isinstance(raw_slot, (int, float)) and not isinstance(raw_slot, bool):
        return float(raw_slot)
    if isinstance(raw_slot, datetime):
        dt = raw_slot if raw_slot.tzinfo is not None else raw_slot.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    text = str(raw_slot or "").strip()
    if not text:
        return 0.0
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def validate_bbg_mirror_files(csv_path: Path, xlsx_path: Path) -> dict[str, Any]:
    """Validate staged BBG CSV and XLSX files before replacing existing files in `<data_root>/temp/` (§2.3 item 3).

    Column indices are hardcoded to match `.agy/oc1/openclaw/scripts/bbg_export_to_csv.py:30-38`:
    - `cyc_price`: (0, 1)
    - `cyc_rsi14`: (3, 4)
    - `momentum_rsi`: (6, 7)
    - `qqq_vol_1m`: (9, 10)
    - `qqq_vol_3m`: (12, 13)
    - `ah_price`: (15, 16)
    - `ah_rsi30`: (18, 19)
    Header row with fewer than 20 columns fails validation immediately; short data rows
    skip missing series columns and count only valid points per series (`bbg_export_to_csv.py:95-99`).
    """
    if not xlsx_path.is_file() or xlsx_path.stat().st_size == 0:
        return {"ok": False, "reason": "xlsx_missing_or_empty"}
    if not zipfile.is_zipfile(xlsx_path):
        return {"ok": False, "reason": "xlsx_not_valid_zip"}
    try:
        with zipfile.ZipFile(xlsx_path, "r") as zf:
            if not zf.namelist() or zf.testzip() is not None:
                return {"ok": False, "reason": "xlsx_corrupt_zip"}
    except Exception as exc:
        return {"ok": False, "reason": f"xlsx_zip_error:{type(exc).__name__}"}

    if not csv_path.is_file() or csv_path.stat().st_size == 0:
        return {"ok": False, "reason": "csv_missing_or_empty"}
    try:
        raw_text = csv_path.read_text(encoding="utf-8")
    except Exception as exc:
        return {"ok": False, "reason": f"csv_read_error:{type(exc).__name__}"}

    if BBG_FORMULA_ERROR_RE.search(raw_text):
        return {"ok": False, "reason": "csv_contains_formula_error"}

    lines_count = len(raw_text.splitlines())
    if lines_count < BBG_MIN_LINES:
        return {"ok": False, "reason": f"csv_lines_below_252:{lines_count}"}

    try:
        rows = list(csv.reader(io.StringIO(raw_text)))
    except Exception as exc:
        return {"ok": False, "reason": f"csv_parse_error:{type(exc).__name__}"}

    if len(rows) < 2:
        return {"ok": False, "reason": "csv_missing_data_rows"}

    header = [str(col).strip() for col in rows[0]]
    if len(header) < 20:
        return {"ok": False, "reason": f"csv_columns_below_20:{len(header)}"}

    data_rows = rows[1:]
    counts: dict[str, int] = {name: 0 for name in BBG_REQUIRED_SERIES}
    last_dates: dict[str, str] = {name: "" for name in BBG_REQUIRED_SERIES}

    for row in data_rows:
        for name, (d_col, v_col) in BBG_REQUIRED_SERIES.items():
            if len(row) <= v_col or len(row) <= d_col:
                continue
            d_str = str(row[d_col]).strip()
            v_str = str(row[v_col]).strip()
            if not d_str or not v_str or v_str == "None":
                continue
            try:
                num = float(v_str)
            except ValueError:
                continue
            if math.isnan(num) or math.isinf(num):
                continue
            counts[name] += 1
            if d_str >= last_dates[name]:
                last_dates[name] = d_str

    for name in BBG_REQUIRED_SERIES:
        if counts[name] < BBG_MIN_LINES:
            return {
                "ok": False,
                "reason": f"series_below_252:{name}:{counts[name]}",
                "counts": counts,
                "last_dates": last_dates,
            }

    return {
        "ok": True,
        "lines": lines_count,
        "counts": counts,
        "last_dates": last_dates,
    }


def _has_non_dalton_bbg_refresh_process(
    rows: list[tuple[int, int, str, str]] | list[tuple[int, int, str]],
    *,
    dalton_pgids: set[int],
    data_root: Path,
) -> bool:
    """Return True if any non-Dalton `bbg_remote_refresh.sh` process is running on the host."""
    norm_rows = _normalize_ps_rows(rows) or []
    data_root_str = str(data_root)
    for _pid, pgid, _lstart, cmd in norm_rows:
        if "bbg_remote_refresh.sh" not in cmd:
            continue
        if pgid in dalton_pgids:
            continue
        if HOST_TASK_GATE_FLAG in cmd or data_root_str in cmd:
            continue
        return True
    return False


def _stage_and_commit_bbg_mirror(
    *,
    ocw_root: Path,
    data_root: Path,
) -> tuple[int, str]:
    """Atomically stage and validate OpenClaw BBG CSV/XLSX into `<data_root>/temp/`."""
    src_csv = ocw_root / "temp" / "bbg_data_latest.csv"
    src_xlsx = ocw_root / "temp" / "bbg_data_remote.xlsx"
    dst_dir = data_root / "temp"
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_csv = dst_dir / "bbg_data_latest.csv"
    dst_xlsx = dst_dir / "bbg_data_remote.xlsx"

    if not src_csv.is_file() or not src_xlsx.is_file():
        err_out = {
            "ok": False,
            "error": "source_files_missing",
            "reason": "source_files_missing",
            "source": "openclaw_mirror",
        }
        return 1, json.dumps(err_out, ensure_ascii=False) + "\n"

    tag = f"{os.getpid()}.{uuid.uuid4().hex[:8]}"
    tmp_csv = dst_dir / f".bbg_data_latest.csv.{tag}.tmp"
    tmp_xlsx = dst_dir / f".bbg_data_remote.xlsx.{tag}.tmp"
    try:
        shutil.copy2(src_csv, tmp_csv)
        shutil.copy2(src_xlsx, tmp_xlsx)
        verdict = validate_bbg_mirror_files(tmp_csv, tmp_xlsx)
        if not verdict.get("ok"):
            tmp_csv.unlink(missing_ok=True)
            tmp_xlsx.unlink(missing_ok=True)
            reason = str(verdict.get("reason") or "validation_failed")
            err_out = {
                "ok": False,
                "error": reason,
                "reason": reason,
                "source": "openclaw_mirror",
            }
            return 1, json.dumps(err_out, ensure_ascii=False) + "\n"

        os.replace(tmp_xlsx, dst_xlsx)
        os.replace(tmp_csv, dst_csv)
        out = {
            "ok": True,
            "lines": int(verdict["lines"]),
            "source": "openclaw_mirror",
            "path": str(dst_csv),
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "detail": {
                "counts": verdict["counts"],
                "last_dates": verdict["last_dates"],
            },
        }
        return 0, json.dumps(out, ensure_ascii=False) + "\n"
    finally:
        tmp_csv.unlink(missing_ok=True)
        tmp_xlsx.unlink(missing_ok=True)


def run_bbg_mirror_sync(
    *,
    ocw_root: Path | None = None,
    openclaw_workspace: Path | None = None,
    data_root: Path,
    scheduled_slot_utc: Any,
    timeout_s: float = 900.0,
    poll_interval_s: float = 15.0,
    dalton_pgids: set[int] | None = None,
    clock_fn: Any = time.monotonic,
    sleep_fn: Any = time.sleep,
    process_list_fn: Any = None,
    ps_list_fn: Any = None,
    redactor: HostSecretRedactor | None = None,
    stream_stdout: Any = None,
) -> tuple[int, str]:
    """Synchronously wait for OpenClaw BBG completion and atomically mirror/validate into `<data_root>/temp/`.

    On every poll iteration, prints a redacted progress line (`waiting for openclaw update: mtime=..., openclaw_running=...`)
    so the parent bridge/daemon's no-output timeout monitor is refreshed while waiting up to `timeout_s - 60`.
    """
    resolved_ocw_root = Path(ocw_root if ocw_root is not None else openclaw_workspace)
    list_fn = ps_list_fn or process_list_fn or _list_host_processes_ps
    active_redactor = redactor or HostSecretRedactor()
    slot_epoch = _parse_slot_utc_epoch(scheduled_slot_utc)
    own_pgids = set(dalton_pgids or set())
    try:
        own_pgids.add(os.getpgrp())
    except OSError:
        pass
    src_csv = resolved_ocw_root / "temp" / "bbg_data_latest.csv"
    deadline_wait_s = max(0.0, float(timeout_s) - 60.0)
    start_mono = float(clock_fn())
    progress_lines: list[str] = []

    while True:
        if src_csv.is_file():
            mtime_val = float(src_csv.stat().st_mtime)
            csv_ready = mtime_val >= slot_epoch
            mtime_str = f"{mtime_val:.3f}"
        else:
            csv_ready = False
            mtime_str = "missing"
        raw_rows = list_fn()
        norm_rows = _normalize_ps_rows(raw_rows)
        if norm_rows is None:
            busy = True
        else:
            busy = _has_non_dalton_bbg_refresh_process(
                norm_rows, dalton_pgids=own_pgids, data_root=data_root
            )
        if csv_ready and not busy:
            break
        progress_line = active_redactor.redact_text(
            f"waiting for openclaw update: mtime={mtime_str}, openclaw_running={busy}\n"
        )
        progress_lines.append(progress_line)
        if stream_stdout is not None:
            stream_stdout.write(progress_line)
            stream_stdout.flush()

        elapsed = float(clock_fn()) - start_mono
        if elapsed >= deadline_wait_s:
            err_out = {
                "ok": False,
                "error": "openclaw_not_updated",
                "reason": "openclaw_not_updated",
                "source": "openclaw_mirror",
            }
            final_line = active_redactor.redact_text(
                json.dumps(err_out, ensure_ascii=False) + "\n"
            )
            if stream_stdout is not None:
                return 1, final_line
            return 1, "".join(progress_lines) + final_line
        step = min(float(poll_interval_s), max(0.0, deadline_wait_s - elapsed))
        sleep_fn(step if step > 0 else float(poll_interval_s))

    rc, final_json = _stage_and_commit_bbg_mirror(
        ocw_root=resolved_ocw_root, data_root=data_root
    )
    redacted_final = active_redactor.redact_text(final_json)
    if stream_stdout is not None:
        return rc, redacted_final
    return rc, "".join(progress_lines) + redacted_final


def _run_host_task_gate_cli(argv: list[str]) -> int:
    """Entry point for the `--dalton-host-task-gate` wrapper process (§2.3 item 3).

    Blocks on stdin waiting for release signal (`b"GO\\n"`). If stdin closes before release,
    exits immediately without executing the task.
    """
    try:
        idx = argv.index(HOST_TASK_GATE_FLAG)
        rem = argv[idx + 1 :]
    except ValueError:
        return 1
    if not rem:
        return 1

    spec: dict[str, Any]
    try:
        parsed = json.loads(rem[0])
        if isinstance(parsed, dict) and len(rem) == 1:
            spec = parsed
        else:
            spec = {"mode": "command", "command_argv": [str(x) for x in rem]}
    except Exception:
        spec = {"mode": "command", "command_argv": [str(x) for x in rem]}

    release_line = sys.stdin.buffer.readline()
    if release_line not in (b"GO\n", b"1\n", b"RELEASE\n"):
        return 1

    mode = str(spec.get("mode") or "command")
    if mode == "hold_until_eof":
        try:
            sys.stdin.buffer.read()
        except Exception:
            pass
        return 0

    if mode == "mirror":
        redactor = HostSecretRedactor()
        rc, out_str = run_bbg_mirror_sync(
            ocw_root=Path(spec["ocw_root"]),
            data_root=Path(spec["data_root"]),
            scheduled_slot_utc=spec.get("scheduled_slot_utc"),
            timeout_s=float(spec.get("timeout_s", 900.0)),
            poll_interval_s=float(spec.get("poll_interval_s", 15.0)),
            redactor=redactor,
            stream_stdout=sys.stdout,
        )
        if out_str:
            sys.stdout.write(out_str)
            sys.stdout.flush()
        return int(rc)

    cmd_argv = spec.get("command_argv")
    if not isinstance(cmd_argv, list) or not cmd_argv:
        return 1
    cwd = spec.get("cwd") or None
    # DALTON-HOOK(host-job-secrets): re-enforce manifest allowlist in gate->child Hop 2
    hop2_entry = _resolve_host_task_manifest_entry(str(spec.get("job_key") or ""))
    hop2_secrets: dict[str, str] = {}
    hop2_plain_env: dict[str, str] = {}
    if hop2_entry is not None:
        for name in getattr(hop2_entry, "secret_names", ()):
            clean_name = str(name).strip()
            if clean_name and clean_name in os.environ:
                hop2_secrets[clean_name] = os.environ[clean_name]
        for k, v in (getattr(hop2_entry, "env", None) or {}).items():
            clean_k = str(k).strip()
            if clean_k and v is not None:
                hop2_plain_env[clean_k] = str(v)
    child = subprocess.Popen(
        [str(x) for x in cmd_argv],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        start_new_session=False,
        env=bridge_subprocess_env.build_host_task_subprocess_env(
            dict(os.environ),
            allowed_secrets=hop2_secrets,
            plain_env=hop2_plain_env,
        ),
    )

    def _forward_term(signum: int, _frame: Any) -> None:
        try:
            child.send_signal(signum)
        except Exception:
            pass

    signal.signal(signal.SIGTERM, _forward_term)
    signal.signal(signal.SIGINT, _forward_term)
    return int(child.wait())


if __name__ == "__main__":
    if HOST_TASK_GATE_FLAG in sys.argv:
        sys.exit(_run_host_task_gate_cli(sys.argv))
