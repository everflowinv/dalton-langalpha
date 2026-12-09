#!/usr/bin/env python3
"""Everflow production operations probe for Google Workspace official MCP migration (§7.1(1), §7.4).

Subcommands:
  - ``prod-readonly-check`` (alias ``calendar``, Probe ① Stage B1): ALWAYS strictly
    read-only. Verifies host ``gws`` account and target calendar ID against the running
    research bridge BEFORE any MCP call, computes the EST/EDT query window in UTC within
    the executor's 400-day cap (safe across DST transitions), validates actual emitted
    MCP request timezone and local timestamps, strictly validates raw response structure
    (requiring key event fields: id, summary, start, end), verifies page-2 pagination
    directly with the first response's ``nextPageToken`` (failing for manual verification
    if a full first batch lacks a cursor), and supports ``--legacy-only`` for standalone
    rollback self-checks of ``legacy_gws`` without depending on official MCP availability.
    Never creates or deletes any calendar event.
  - ``prod-write-roundtrip`` (Probe ① Stage B2): explicit write probe for cutover
    sign-off. Requires owner write authorization (exits non-zero when missing). Pins the
    precheck-verified connection identity, ``auth_epoch``, and target sub-calendar and
    passes that pinned target explicitly to the executor for ALL three samples (canonical
    and both legacy markers ``"Scanned "`` / ``"扫描日期："``); performs full paginated
    marker recovery and ``get_event`` read-back verification for every hit before
    deletion; performs bounded repeated read-backs on create timeout/uncertainty before
    concluding "not created"; verifies cross-channel read-back via the running research
    bridge's restricted ``gws`` subprocess; confirms every deleted event is gone via
    explicit HTTP 404/410 on ``get_event`` plus complete paginated ``list_events``
    read-back; and exits non-zero with sanitized ``recovery_info`` whenever any step is
    uncertain.
  - ``drain``: polls PostgreSQL ``automation_executions`` (waiting on all unsettled
    ``pending``, ``waiting``, and ``running`` executions, plus host prepare locks
    ``locks/prepare_<period>.lock`` + ``locks/execution_<id>.lock`` +
    ``state/research-images/worker.lock`` for ``--target mail``) until idle, exiting 2
    on timeout and 1 if lock files or host config cannot be read.
  - ``mail-shadow-streak``: accounts consecutive green market-digest shadow shifts
    against live cron schedules and execution terminal states.

Never prints or logs OAuth tokens, refresh tokens, client secrets, raw full calendar IDs,
or full event contents.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from typing import Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from psycopg.conninfo import conninfo_to_dict  # noqa: E402

BRIDGE_RUNTIME_INFO_PATH = "/internal/tracker-calendar/runtime-info"
BRIDGE_LEGACY_GWS_PATH = "/internal/tracker-calendar/legacy-gws"
DRAIN_TIMEOUT_EXIT_CODE = 2
READONLY_SKIP_REASON = "跳过：只读核验不执行写入往返（请显式运行 prod-write-roundtrip）"
_ET = ZoneInfo("America/New_York")
_UNSETTLED_EXECUTION_STATUSES: tuple[str, ...] = ("pending", "waiting", "running")

# UTC query window span for B1: 399 days in UTC is strictly <= TRACKER_GCAL_MAX_WINDOW (400d)
# across every EST/EDT DST transition and strictly > 366d so it always spans both EST and EDT.
B1_UTC_WINDOW_DAYS = 399
B1_FIRST_PAGE_LIMIT = 10

B2_RECOVERY_MAX_PAGES = 20
B2_RECOVERY_PAGE_SIZE = 50
B2_UNCERTAIN_CREATE_READBACK_ATTEMPTS = 3
B2_UNCERTAIN_CREATE_RETRY_DELAY_S = 2.0


def _mask_calendar_id(calendar_id: str | None) -> str:
    cleaned = str(calendar_id or "").strip()
    if not cleaned:
        return "<unset>"
    if len(cleaned) <= 8:
        return "***"
    return f"***{cleaned[-6:]}"


def _make_check(
    name: str,
    status: Literal["passed", "failed", "skipped"],
    reason: str,
    **details: Any,
) -> dict[str, Any]:
    """Build a uniform probe sub-check entry (never includes secrets or raw calendar IDs)."""
    entry: dict[str, Any] = {
        "name": name,
        "status": status,
        "ok": status != "failed",
        "reason": reason,
    }
    if details:
        entry["details"] = details
    return entry


class MailLockCheckError(RuntimeError):
    """Raised when mail prepare config, host service config, or lock files cannot be read or validated."""


class DeploymentEnvFileError(RuntimeError):
    """Raised when an explicitly specified deployment env file cannot be read or parsed."""


_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def extract_database_name(database_url: str) -> str:
    """Extract the effective database name from a PostgreSQL URI or libpq conninfo string.

    Uses ``psycopg.conninfo.conninfo_to_dict`` so query parameters such as
    ``?dbname=...`` override the URL path exactly as libpq does.
    """
    raw = str(database_url or "").strip()
    if not raw:
        return ""
    try:
        parsed = conninfo_to_dict(raw)
    except Exception:
        return ""
    return str(parsed.get("dbname") or "").strip()


@asynccontextmanager
async def open_probe_db_pool() -> AsyncIterator[Any]:
    """Ensure the shared psycopg AsyncConnectionPool is open for probe DB queries, closing if opened here."""
    from src.server.database.pool import get_or_create_pool

    pool = get_or_create_pool()
    opened_here = False
    if pool.closed:
        await pool.open()
        opened_here = True
    try:
        yield pool
    finally:
        if opened_here:
            await pool.close()


def _configured_pool_database_name() -> str:
    from src.server.database.pool import get_db_connection_string

    return extract_database_name(get_db_connection_string())


def _probe_flock_state(path: Path) -> bool:
    """Return True if an exclusive flock is currently held on ``path``."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise MailLockCheckError(f"cannot stat lock file {path.name}: {exc}") from exc

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise MailLockCheckError(f"lock path is not a regular file: {path.name}")

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise MailLockCheckError(f"cannot read lock file {path.name}: {exc}") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError as exc:
            raise MailLockCheckError(f"cannot inspect flock on {path.name}: {exc}") from exc
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
    finally:
        os.close(fd)


def _parse_quoted_env_value(val: str, *, path: Path, lineno: int, strict: bool) -> str:
    quote = val[0]
    close_idx = -1
    escaped = False
    for idx in range(1, len(val)):
        ch = val[idx]
        if quote == '"' and escaped:
            escaped = False
            continue
        if quote == '"' and ch == "\\":
            escaped = True
            continue
        if ch == quote:
            close_idx = idx
            break
    if close_idx == -1:
        if strict:
            raise ValueError(f"unterminated quote in env file at {path}:{lineno}")
        return val
    trailing = val[close_idx + 1 :].strip()
    if trailing and not trailing.startswith("#"):
        if strict:
            raise ValueError(
                f"invalid trailing characters after quoted value in env file at {path}:{lineno}"
            )
        return val
    return val[1:close_idx]


def _read_simple_env_file(path: Path, *, strict: bool = False) -> dict[str, str]:
    """Read simple ``KEY=VALUE`` lines from a regular env file without following symlinks."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise OSError(f"env file is not a regular file: {path}")
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise OSError(f"env file is not a regular file: {path}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw_bytes = fh.read()
    finally:
        if fd >= 0:
            os.close(fd)
    text = raw_bytes.decode("utf-8")
    out: dict[str, str] = {}
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            if strict:
                raise ValueError(f"invalid env file syntax at {path}:{lineno}: missing '='")
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key or (strict and not _ENV_KEY_RE.match(key)):
            if strict:
                raise ValueError(f"invalid env file key at {path}:{lineno}")
            continue
        if val and val[0] in ("'", '"'):
            val = _parse_quoted_env_value(val, path=path, lineno=lineno, strict=strict)
        out[key] = val
    return out


def load_deployment_env(
    *,
    env_file: Path | None = None,
    environ: dict[str, str] | None = None,
) -> dict[str, str]:
    """Load deployment ``.env`` values into ``environ`` using ``setdefault`` semantics.

    Already-exported process environment variables and explicit CLI flags always take
    precedence over the deployment ``.env`` file (Batch 1 leftover fix).

    When an env file is explicitly specified (via ``env_file`` / ``--env-file`` or
    ``DALTON_ENV_FILE``), any read or parse failure raises ``DeploymentEnvFileError``
    instead of falling back to the current process environment.
    """
    target_env = os.environ if environ is None else environ
    is_explicit = False
    if env_file is not None:
        raw_explicit = str(env_file).strip()
        if not raw_explicit:
            raise DeploymentEnvFileError("explicit --env-file path is empty")
        is_explicit = True
        candidate = Path(raw_explicit).expanduser()
    else:
        raw_env_var = str(target_env.get("DALTON_ENV_FILE") or "").strip()
        if raw_env_var:
            is_explicit = True
            candidate = Path(raw_env_var).expanduser()
        else:
            candidate = REPO_ROOT / ".env"

    if is_explicit:
        try:
            loaded = _read_simple_env_file(candidate, strict=True)
        except (OSError, UnicodeError, ValueError) as exc:
            raise DeploymentEnvFileError(
                f"cannot load deployment env file {candidate}: {exc}"
            ) from exc
    else:
        try:
            loaded = _read_simple_env_file(candidate)
        except (OSError, UnicodeError, ValueError):
            return {}
    applied: dict[str, str] = {}
    for key, val in loaded.items():
        if key not in target_env or not str(target_env.get(key) or "").strip():
            target_env[key] = val
            applied[key] = val
    return applied


def _read_bridge_env_file(path: Path) -> dict[str, str]:
    """Read simple ``KEY=VALUE`` lines from a host bridge env file without following symlinks."""
    try:
        return _read_simple_env_file(path)
    except (OSError, UnicodeError, ValueError) as exc:
        raise MailLockCheckError(f"cannot read bridge env file {path}: {exc}") from exc


def _load_host_bridge_env(*, bridge_env_file: Path | None = None) -> dict[str, str]:
    """Load host service env settings from ``--bridge-env-file``, ``DALTON_BRIDGE_ENV_FILE``,
    or ``~/.config/dalton/researchdata-bridge.env`` when present.
    """
    raw_env_file = (
        str(bridge_env_file).strip()
        if bridge_env_file is not None
        else os.getenv("DALTON_BRIDGE_ENV_FILE", "").strip()
    )
    env_file_explicit = bool(raw_env_file)
    env_path = (
        Path(raw_env_file).expanduser()
        if env_file_explicit
        else Path.home() / ".config" / "dalton" / "researchdata-bridge.env"
    )
    try:
        os.lstat(env_path)
    except FileNotFoundError:
        if env_file_explicit:
            raise MailLockCheckError(f"bridge env file not found: {env_path}") from None
        return {}
    except OSError as exc:
        if env_file_explicit:
            raise MailLockCheckError(f"cannot access bridge env file {env_path}: {exc}") from exc
        return {}
    return _read_bridge_env_file(env_path)


def _resolve_host_path_setting(
    *,
    explicit_path: Path | None,
    env_key: str,
    bridge_env: Mapping[str, str],
    require_absolute: bool = True,
) -> Path | None:
    """Resolve one path setting from explicit CLI arg, host bridge env file, and process env."""
    if explicit_path is not None:
        explicit = Path(explicit_path).expanduser()
        if require_absolute and not explicit.is_absolute():
            raise MailLockCheckError(f"{env_key} must be an absolute path")
        return explicit

    raw_from_file = str(bridge_env.get(env_key) or "").strip()
    from_env_file: Path | None = None
    if raw_from_file:
        cand = Path(raw_from_file).expanduser()
        if require_absolute and not cand.is_absolute():
            raise MailLockCheckError(f"bridge env {env_key} must be an absolute path")
        from_env_file = cand

    raw_from_proc = os.getenv(env_key, "").strip()
    from_proc: Path | None = None
    if raw_from_proc:
        cand = Path(raw_from_proc).expanduser()
        if require_absolute and not cand.is_absolute():
            raise MailLockCheckError(f"{env_key} must be an absolute path")
        from_proc = cand

    if from_env_file is not None and from_proc is not None:
        if from_env_file.resolve() != from_proc.resolve():
            raise MailLockCheckError(
                f"bridge env {env_key} does not match process {env_key}"
            )
        return from_env_file
    return from_env_file or from_proc


def resolve_mail_prepare_state_root(
    *,
    prepare_config_path: Path | None = None,
    state_root: Path | None = None,
    bridge_env_file: Path | None = None,
) -> Path:
    """Resolve the authoritative market-digest prepare state directory from CLI, host bridge env, or process env."""
    bridge_env = (
        {}
        if (prepare_config_path is not None and state_root is not None)
        else _load_host_bridge_env(bridge_env_file=bridge_env_file)
    )
    cfg_path = _resolve_host_path_setting(
        explicit_path=prepare_config_path,
        env_key="DALTON_MARKET_DIGEST_PREPARE_CONFIG",
        bridge_env=bridge_env,
        require_absolute=False,
    )
    resolved_from_arg = _resolve_host_path_setting(
        explicit_path=state_root,
        env_key="DALTON_MARKET_DIGEST_STATE_ROOT",
        bridge_env=bridge_env,
        require_absolute=True,
    )

    resolved_from_cfg: Path | None = None
    if cfg_path is not None:
        if cfg_path.is_symlink() or not cfg_path.is_file():
            raise MailLockCheckError(f"prepare config not found or invalid: {cfg_path}")
        try:
            from scripts.dalton.market_digest_inputs import load_prepare_config

            loaded = load_prepare_config(config_path=cfg_path)
            resolved_from_cfg = Path(loaded.state_root)
        except Exception:
            try:
                parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise MailLockCheckError(f"cannot read prepare config: {exc}") from exc
            if not isinstance(parsed, dict) or not isinstance(parsed.get("state_root"), str):
                raise MailLockCheckError("prepare config is missing string 'state_root'")
            raw_sr = parsed["state_root"].strip()
            if not raw_sr or not Path(raw_sr).is_absolute():
                raise MailLockCheckError("prepare config 'state_root' must be an absolute path")
            resolved_from_cfg = Path(raw_sr)

    if resolved_from_cfg is not None and resolved_from_arg is not None:
        if resolved_from_cfg.resolve() != resolved_from_arg.resolve():
            raise MailLockCheckError(
                "prepare config state_root does not match DALTON_MARKET_DIGEST_STATE_ROOT"
            )
        chosen = resolved_from_cfg
    else:
        chosen = resolved_from_cfg or resolved_from_arg

    if chosen is None:
        raise MailLockCheckError(
            "market-digest prepare state_root is not configured "
            "(set DALTON_MARKET_DIGEST_PREPARE_CONFIG or DALTON_MARKET_DIGEST_STATE_ROOT "
            "in researchdata-bridge.env or environment)"
        )
    if chosen.is_symlink():
        raise MailLockCheckError("market-digest state_root must not be a symlink")
    return chosen


def resolve_mail_research_home(
    *,
    research_home: Path | None = None,
    bridge_env_file: Path | None = None,
) -> Path:
    """Resolve ``DALTON_RESEARCH_HOME`` from actual host service config for ``worker.lock`` checks."""
    if research_home is not None:
        explicit = Path(research_home).expanduser()
        if explicit.is_symlink():
            raise MailLockCheckError("research_home must not be a symlink")
        if not explicit.is_absolute():
            raise MailLockCheckError("research_home must be an absolute path")
        return explicit

    bridge_env = _load_host_bridge_env(bridge_env_file=bridge_env_file)
    resolved = _resolve_host_path_setting(
        explicit_path=None,
        env_key="DALTON_RESEARCH_HOME",
        bridge_env=bridge_env,
        require_absolute=True,
    )
    chosen = resolved or (
        Path.home() / "Library" / "Application Support" / "Everflow" / "research"
    )
    if chosen.is_symlink():
        raise MailLockCheckError("research_home must not be a symlink")
    return chosen


def check_mail_host_locks(
    state_root: Path,
    *,
    research_home: Path | None = None,
    bridge_env_file: Path | None = None,
) -> list[str]:
    """Return names of currently held mail prepare/execution and image worker lock files."""
    if state_root.is_symlink():
        raise MailLockCheckError("state_root must not be a symlink")

    lock_dir = state_root / "locks"
    candidates: list[Path] = []
    if lock_dir.is_symlink():
        raise MailLockCheckError("locks directory must not be a symlink")
    if lock_dir.exists():
        if not lock_dir.is_dir():
            raise MailLockCheckError("locks path is not a directory")
        try:
            entries = sorted(lock_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            raise MailLockCheckError(f"cannot list locks directory: {exc}") from exc

        seen_paths: set[Path] = set()
        for fixed_name in ("prepare_AM.lock", "prepare_PM.lock"):
            fixed = lock_dir / fixed_name
            seen_paths.add(fixed)
            candidates.append(fixed)
        for entry in entries:
            name = entry.name
            if (name.startswith("prepare_") or name.startswith("execution_")) and name.endswith(
                ".lock"
            ):
                if entry not in seen_paths:
                    seen_paths.add(entry)
                    candidates.append(entry)

    held: list[str] = []
    for lock_path in candidates:
        if _probe_flock_state(lock_path):
            held.append(str(lock_path.relative_to(state_root)))

    effective_home = resolve_mail_research_home(
        research_home=research_home,
        bridge_env_file=bridge_env_file,
    )
    state_sub = effective_home / "state"
    images_sub = state_sub / "research-images"
    for parent_dir in (effective_home, state_sub, images_sub):
        try:
            st = os.lstat(parent_dir)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise MailLockCheckError(f"cannot inspect {parent_dir.name}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise MailLockCheckError(
                f"research images lock parent is not a directory: {parent_dir.name}"
            )

    worker_lock = images_sub / "worker.lock"
    if _probe_flock_state(worker_lock):
        held.append(str(worker_lock.relative_to(effective_home)))

    return held


async def _count_running_executions(
    automation_ids: Sequence[str],
    *,
    conn: Any = None,
) -> int:
    from psycopg.rows import dict_row

    from src.server.database.pool import get_db_connection

    ids = [str(aid).strip() for aid in automation_ids if str(aid).strip()]
    if not ids:
        return 0
    async with get_db_connection(conn) as owned:
        async with owned.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT COUNT(*)::int AS running_count
                FROM automation_executions
                WHERE automation_id = ANY(%s::uuid[])
                  AND status = ANY(%s::text[])
                """,
                (ids, list(_UNSETTLED_EXECUTION_STATUSES)),
            )
            row = await cur.fetchone()
            return int(row["running_count"]) if row else 0


def resolve_tracker_calendar_bridge_target(
    *,
    bridge_url: str | None = None,
    admin_token: str | None = None,
) -> tuple[str, str, dict[str, str], bool] | None:
    """Resolve tracker-calendar internal endpoint base URL, admin token, and headers by cutover state.

    Shared by ``runtime-info``, ``get_event``, and ``health_check`` probe steps:
    - ``b4_forwarding`` / ``b4_discord_only`` -> ``dalton-research-host`` (``:8951``) +
      ``DALTON_RESEARCH_ADMIN_TOKEN`` (unless explicit ``--bridge-url`` / ``admin_token`` passed).
    - ``b3b_steady`` (or rollback) -> legacy bridge (``:8960``) + ``DALTON_BRIDGE_ADMIN_TOKEN``.
    - ``cutover_mode_conflict`` -> ``None`` (fail-closed).
    """
    from src.dalton.capabilities import ConnectorCutoverState, resolve_connector_cutover_state
    from src.dalton.settings import (
        get_dalton_bridge_admin_token,
        get_dalton_bridge_base_url,
        get_dalton_research_admin_token,
        get_dalton_research_host_base_url,
    )

    cutover_state = resolve_connector_cutover_state()
    if cutover_state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT:
        return None
    use_research_host = cutover_state in (
        ConnectorCutoverState.B4_FORWARDING,
        ConnectorCutoverState.B4_DISCORD_ONLY,
    )
    default_base = (
        get_dalton_research_host_base_url()
        if use_research_host
        else get_dalton_bridge_base_url()
    )
    default_token = (
        get_dalton_research_admin_token()
        if use_research_host
        else get_dalton_bridge_admin_token()
    )
    base = str(bridge_url or default_base or "").strip().rstrip("/")
    token = str(admin_token or default_token or "").strip()
    if not base or not token:
        return None
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Dalton-Bridge-Token": token,
    }
    if use_research_host:
        headers["X-Dalton-Research-Admin-Token"] = token
    return base, token, headers, use_research_host


async def fetch_bridge_tracker_runtime_info(
    *,
    bridge_url: str | None = None,
    admin_token: str | None = None,
    http_client: Any = None,
    timeout_s: float = 20.0,
) -> dict[str, Any] | None:
    """Query the running tracker-calendar host's ``GET /internal/tracker-calendar/runtime-info``."""
    import httpx

    resolved = resolve_tracker_calendar_bridge_target(
        bridge_url=bridge_url,
        admin_token=admin_token,
    )
    if resolved is None:
        return None
    base, _token, headers, _use_research_host = resolved
    url = f"{base}{BRIDGE_RUNTIME_INFO_PATH}"
    timeout_cfg = httpx.Timeout(
        connect=min(5.0, timeout_s),
        read=timeout_s,
        write=timeout_s,
        pool=min(5.0, timeout_s),
    )
    try:
        if http_client is not None:
            resp = await http_client.get(url, headers=headers, timeout=timeout_cfg)
        else:
            async with httpx.AsyncClient(timeout=timeout_cfg, trust_env=False) as owned:
                resp = await owned.get(url, headers=headers)
        if resp.status_code != 200:
            return None
        parsed = resp.json()
    except Exception:
        return None
    if not isinstance(parsed, dict) or parsed.get("ok") is not True:
        return None
    return parsed


def _account_matches_connection(host_account: str | None, conn_row: Any) -> bool:
    cleaned_host = str(host_account or "").strip()
    if not cleaned_host:
        return False
    owner_email = str(getattr(conn_row, "provider_email", None) or "").strip()
    owner_sub = str(getattr(conn_row, "provider_account_id", None) or "").strip()
    if owner_email and cleaned_host.lower() == owner_email.lower():
        return True
    if owner_sub and cleaned_host == owner_sub:
        return True
    return False


async def fetch_bridge_legacy_gws_event(
    *,
    event_id: str,
    bridge_url: str | None = None,
    admin_token: str | None = None,
    http_client: Any = None,
    timeout_s: float = 15.0,
) -> dict[str, Any] | None:
    """Read a single calendar event by ID via the cutover-resolved tracker-calendar host's
    restricted ``gws`` subprocess (``POST /internal/tracker-calendar/legacy-gws`` with
    ``operation='get_event'``).

    Never invokes ``gws`` directly from the current shell environment.
    """
    import httpx

    cleaned_event_id = str(event_id or "").strip()
    if not cleaned_event_id:
        return None
    resolved = resolve_tracker_calendar_bridge_target(
        bridge_url=bridge_url,
        admin_token=admin_token,
    )
    if resolved is None:
        return None
    base, _token, resolved_headers, _use_research_host = resolved
    url = f"{base}{BRIDGE_LEGACY_GWS_PATH}"
    headers = {
        **resolved_headers,
        "Content-Type": "application/json",
    }
    req_body = {
        "operation": "get_event",
        "arguments": {"event_id": cleaned_event_id},
        "timeout_s": min(max(float(timeout_s), 1.0), 25.0),
    }
    timeout_cfg = httpx.Timeout(
        connect=min(5.0, timeout_s),
        read=timeout_s,
        write=timeout_s,
        pool=min(5.0, timeout_s),
    )
    try:
        if http_client is not None:
            resp = await http_client.post(url, json=req_body, headers=headers, timeout=timeout_cfg)
        else:
            async with httpx.AsyncClient(timeout=timeout_cfg, trust_env=False) as owned:
                resp = await owned.post(url, json=req_body, headers=headers)
        if resp.status_code != 200:
            return None
        parsed = resp.json()
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    payload = parsed.get("payload")
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return None
    data = payload.get("data")
    return dict(data) if isinstance(data, Mapping) else None


async def fetch_bridge_legacy_gws_health(
    *,
    bridge_url: str | None = None,
    admin_token: str | None = None,
    http_client: Any = None,
    timeout_s: float = 20.0,
) -> dict[str, Any] | None:
    """Invoke ``POST /internal/tracker-calendar/legacy-gws`` with ``health_check``
    against the cutover-resolved tracker-calendar host."""
    import httpx

    resolved = resolve_tracker_calendar_bridge_target(
        bridge_url=bridge_url,
        admin_token=admin_token,
    )
    if resolved is None:
        return None
    base, _token, resolved_headers, _use_research_host = resolved
    url = f"{base}{BRIDGE_LEGACY_GWS_PATH}"
    headers = {
        **resolved_headers,
        "Content-Type": "application/json",
    }
    req_body = {"operation": "health_check", "arguments": {}, "timeout_s": min(timeout_s, 25.0)}
    timeout_cfg = httpx.Timeout(
        connect=min(5.0, timeout_s),
        read=timeout_s,
        write=timeout_s,
        pool=min(5.0, timeout_s),
    )
    try:
        if http_client is not None:
            resp = await http_client.post(url, json=req_body, headers=headers, timeout=timeout_cfg)
        else:
            async with httpx.AsyncClient(timeout=timeout_cfg, trust_env=False) as owned:
                resp = await owned.post(url, json=req_body, headers=headers)
        if resp.status_code != 200:
            return None
        parsed = resp.json()
    except Exception:
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("payload"), dict):
        return None
    return parsed["payload"]


def _window_spans_est_and_edt(start_et: datetime, end_et: datetime) -> tuple[bool, list[str]]:
    """Verify the given ET window crosses both EST (-05:00) and EDT (-04:00) offsets."""
    offsets: set[str] = set()
    cursor = start_et.astimezone(_ET)
    end_tz = end_et.astimezone(_ET)
    while cursor <= end_tz:
        off = cursor.utcoffset()
        if off is not None:
            total_min = int(off.total_seconds() // 60)
            sign = "+" if total_min >= 0 else "-"
            h, m = divmod(abs(total_min), 60)
            offsets.add(f"{sign}{h:02d}:{m:02d}")
        cursor = (cursor + timedelta(days=30)).astimezone(_ET)
    end_off = end_tz.utcoffset()
    if end_off is not None:
        total_min = int(end_off.total_seconds() // 60)
        sign = "+" if total_min >= 0 else "-"
        h, m = divmod(abs(total_min), 60)
        offsets.add(f"{sign}{h:02d}:{m:02d}")
    sorted_offsets = sorted(offsets)
    return ("-05:00" in offsets and "-04:00" in offsets), sorted_offsets


def _compute_utc_bounded_est_edt_window(ref_now: datetime) -> tuple[datetime, datetime]:
    """Compute a query window in UTC strictly within ``TRACKER_GCAL_MAX_WINDOW`` (400 days)
    even across EST/EDT DST transitions, while spanning both EST (-05:00) and EDT (-04:00).
    """
    ref_utc = ref_now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    end_utc = ref_utc + timedelta(days=B1_UTC_WINDOW_DAYS)
    return ref_utc.astimezone(_ET), end_utc.astimezone(_ET)


# ---------------------------------------------------------------------------
# Recording MCP wrapper & strict response validators for Stage B1 / B2
# ---------------------------------------------------------------------------


class _RecordingGoogleMCPClient:
    """Thin wrapper around a ``GoogleCalendarClientProtocol`` that records exact MCP calls
    and raw responses so B1 can verify real ``timeZone`` arguments, raw schema, and pagination.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.calls: list[dict[str, Any]] = []

    async def call_mcp_tool(
        self,
        *,
        access_token: str,
        tool_name: str,
        arguments: Mapping[str, Any],
        **kwargs: Any,
    ) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "tool_name": tool_name,
            "arguments": dict(arguments),
            "raw_response": None,
            "error": None,
        }
        self.calls.append(rec)
        try:
            res = await self._inner.call_mcp_tool(
                access_token=access_token,
                tool_name=tool_name,
                arguments=arguments,
                **kwargs,
            )
            rec["raw_response"] = res
            return res
        except Exception as exc:
            rec["error"] = type(exc).__name__
            raise


def _has_valid_event_bound(item: Mapping[str, Any], *, obj_key: str, flat_key: str) -> bool:
    obj = item.get(obj_key)
    if isinstance(obj, Mapping):
        d = obj.get("date")
        dt = obj.get("dateTime")
        if (isinstance(d, str) and d.strip()) or (isinstance(dt, str) and dt.strip()):
            return True
    flat = item.get(flat_key)
    return isinstance(flat, str) and bool(flat.strip())


def _validate_raw_list_events_response(raw: Any) -> tuple[bool, int, str | None, str]:
    """Strictly verify a raw Google Calendar MCP ``list_events`` response structure.

    Requires:
      - ``raw`` is a Mapping containing an explicit ``events`` or ``items`` list
      - Every item is a Mapping carrying key event fields:
        non-empty ``id``/``eventId``, string ``summary``, valid ``start``/``startTime``,
        and valid ``end``/``endTime``
      - Optional ``nextPageToken`` is a string when present
    """
    if not isinstance(raw, Mapping):
        return False, 0, None, "raw_response_not_mapping"
    items_key = None
    if "events" in raw:
        items_key = "events"
    elif "items" in raw:
        items_key = "items"
    if items_key is None or not isinstance(raw.get(items_key), list):
        return False, 0, None, "missing_events_or_items_list"
    items = raw[items_key]
    for idx, item in enumerate(items):
        if not isinstance(item, Mapping):
            return False, len(items), None, f"event_item_{idx}_not_mapping"
        eid = item.get("id") or item.get("eventId")
        if not isinstance(eid, str) or not eid.strip():
            return False, len(items), None, f"event_item_{idx}_missing_id"
        if not isinstance(item.get("summary"), str):
            return False, len(items), None, f"event_item_{idx}_missing_summary"
        if not _has_valid_event_bound(item, obj_key="start", flat_key="startTime"):
            return False, len(items), None, f"event_item_{idx}_missing_start"
        if not _has_valid_event_bound(item, obj_key="end", flat_key="endTime"):
            return False, len(items), None, f"event_item_{idx}_missing_end"
    next_token_raw = raw.get("nextPageToken")
    if next_token_raw is not None and not isinstance(next_token_raw, str):
        return False, len(items), None, "invalid_next_page_token_type"
    next_token = (
        next_token_raw.strip()
        if isinstance(next_token_raw, str) and next_token_raw.strip()
        else None
    )
    return True, len(items), next_token, "ok"


def _is_offset_free_local_iso(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if len(text) != 19 or text[10] != "T":
        return False
    if text.endswith("Z") or "+" in text[10:] or "-" in text[10:]:
        return False
    try:
        datetime.fromisoformat(text)
        return True
    except ValueError:
        return False


async def _run_prod_bridge_precheck(
    *,
    command_name: str,
    owner_id: str,
    expected_calendar_id: str | None,
    bridge_url: str | None,
    bridge_admin_token: str | None,
    bridge_runtime_resolver: Any,
    http_client: Any,
) -> tuple[bool, dict[str, Any]]:
    """Shared Stage B1/B2 precheck against PostgreSQL and the running research bridge."""
    from src.dalton.database import user_integrations as integrations_db
    from src.dalton.integrations.tracker_calendar import has_tracker_read_scope
    from src.dalton.services.user_integrations_oauth import is_tracker_calendar_write_authorized

    cleaned_owner = str(owner_id or "").strip()
    if not cleaned_owner:
        return False, {
            "ok": False,
            "command": command_name,
            "error": "DALTON_TRACKER_CALENDAR_OWNER_ID is not configured",
            "checks": [
                _make_check("owner_configured", "failed", "未配置 DALTON_TRACKER_CALENDAR_OWNER_ID")
            ],
        }

    db_name = _configured_pool_database_name()
    conn_row = await integrations_db.get_connection(
        cleaned_owner, "google", "calendar", decrypt_tokens=False
    )
    if conn_row is None:
        return False, {
            "ok": False,
            "command": command_name,
            "database_name": db_name,
            "error": "owner google/calendar connection not found",
            "checks": [
                _make_check(
                    "owner_connection",
                    "failed",
                    "未找到财报属主的 Google 日历连接记录（断开或撤权清理后连接行已删除）："
                    "请属主在设置页重新连接、授予财报写入权限并绑定子日历后重跑",
                )
            ],
        }

    if bridge_runtime_resolver is not None:
        bridge_info = await bridge_runtime_resolver()
    else:
        bridge_info = await fetch_bridge_tracker_runtime_info(
            bridge_url=bridge_url,
            admin_token=bridge_admin_token,
            http_client=http_client,
        )

    bridge_reachable = isinstance(bridge_info, dict) and bridge_info.get("ok") is True
    host_gws_account = (
        str(bridge_info.get("host_gws_account") or "").strip() if bridge_reachable else ""
    )
    bridge_cal_id = (
        str(bridge_info.get("calendar_id") or "").strip() if bridge_reachable else ""
    )
    bridge_gcal_backend = (
        str(bridge_info.get("gcal_backend") or "").strip() if bridge_reachable else ""
    )

    account_matched = bridge_reachable and _account_matches_connection(host_gws_account, conn_row)
    prefs = dict(conn_row.preferences or {})
    configured_cal_id = str(prefs.get("tracker_calendar_id") or "").strip()
    cli_cal_id = str(expected_calendar_id or "").strip()
    calendar_id_matched = bool(
        bridge_reachable
        and configured_cal_id
        and bridge_cal_id
        and configured_cal_id == bridge_cal_id
        and (not cli_cal_id or cli_cal_id == bridge_cal_id)
    )

    if not bridge_reachable or not account_matched or not calendar_id_matched:
        mismatch_reasons: list[str] = []
        if not bridge_reachable:
            mismatch_reasons.append(
                "running researchdata bridge runtime-info could not be queried"
            )
        else:
            if not account_matched:
                mismatch_reasons.append(
                    "running bridge gws account does not match owner connection account"
                )
            if not calendar_id_matched:
                if cli_cal_id and bridge_cal_id and cli_cal_id != bridge_cal_id:
                    mismatch_reasons.append(
                        "--calendar-id does not match running bridge target calendar ID"
                    )
                else:
                    mismatch_reasons.append(
                        "owner tracker_calendar_id does not match running bridge target calendar ID"
                    )
        return False, {
            "ok": False,
            "command": command_name,
            "database_name": db_name,
            "owner_id": cleaned_owner,
            "provider_account_bound": bool(conn_row.provider_account_id),
            "connection_status": str(conn_row.status),
            "auth_epoch": conn_row.auth_epoch,
            "bridge_reachable": bridge_reachable,
            "account_matched": account_matched,
            "calendar_id_matched": calendar_id_matched,
            "error": "precheck_failed",
            "reasons": mismatch_reasons,
            "checks": [
                _make_check(
                    "bridge_precheck",
                    "failed",
                    "；".join(mismatch_reasons),
                    bridge_reachable=bridge_reachable,
                    account_matched=account_matched,
                    calendar_id_matched=calendar_id_matched,
                )
            ],
        }

    return True, {
        "db_name": db_name,
        "cleaned_owner": cleaned_owner,
        "conn_row": conn_row,
        "bridge_reachable": True,
        "bridge_cal_id": bridge_cal_id,
        "bridge_gcal_backend": bridge_gcal_backend,
        "has_read": has_tracker_read_scope(conn_row.granted_scopes),
        "has_write": is_tracker_calendar_write_authorized(conn_row, user_id=cleaned_owner),
        "connection_status": str(conn_row.status),
    }


async def _current_connection_status(owner_id: str) -> str:
    from src.dalton.database import user_integrations as integrations_db

    row = await integrations_db.get_connection(
        owner_id, "google", "calendar", decrypt_tokens=False
    )
    return str(row.status) if row is not None else "missing"


async def _acquire_pinned_probe_token(
    *,
    owner_id: str,
    pinned_target: Any,
    oauth_client: Any,
) -> tuple[Any | None, str]:
    """Acquire a fresh access token strictly bound to ``pinned_target`` (connection identity,
    ``auth_epoch``, active status, and target sub-calendar) before and after token refresh.
    """
    from src.dalton.database import user_integrations as integrations_db
    from src.dalton.database.user_integrations import IntegrationStatus
    from src.dalton.integrations import tracker_calendar as tc_mod
    from src.dalton.integrations.tracker_calendar import (
        _pinned_target_matches,
        resolve_tracker_calendar_target_id,
    )

    inactive_statuses = (
        IntegrationStatus.DISCONNECT_PENDING,
        IntegrationStatus.REVOKED_PURGING,
        IntegrationStatus.NEEDS_REAUTH,
    )
    pre_row = await integrations_db.get_connection(
        owner_id, "google", "calendar", decrypt_tokens=False
    )
    if (
        pre_row is None
        or pre_row.status in inactive_statuses
        or not _pinned_target_matches(
            pinned_target,
            oauth_client_id=pre_row.oauth_client_id,
            provider_account_id=pre_row.provider_account_id,
            auth_epoch=pre_row.auth_epoch,
            calendar_id=resolve_tracker_calendar_target_id(pre_row),
        )
    ):
        return None, "pinned_target_mismatch"

    try:
        fresh = await tc_mod.ensure_fresh_access_token(
            owner_id,
            "google",
            "calendar",
            google_client=oauth_client,
        )
    except Exception as exc:
        return None, f"token_error:{type(exc).__name__}"

    bound_row = await integrations_db.get_connection(
        owner_id, "google", "calendar", decrypt_tokens=False
    )
    bound_cal = resolve_tracker_calendar_target_id(bound_row) if bound_row is not None else ""
    if (
        bound_row is None
        or bound_row.status in inactive_statuses
        or not _pinned_target_matches(
            pinned_target,
            oauth_client_id=bound_row.oauth_client_id,
            provider_account_id=bound_row.provider_account_id,
            auth_epoch=bound_row.auth_epoch,
            calendar_id=bound_cal,
        )
        or not _pinned_target_matches(
            pinned_target,
            oauth_client_id=fresh.oauth_client_id,
            provider_account_id=fresh.provider_account_id,
            auth_epoch=fresh.auth_epoch,
            calendar_id=bound_cal,
        )
    ):
        return None, "pinned_target_mismatch"
    return fresh, "ok"


async def _run_legacy_only_readonly_check(
    *,
    expected_calendar_id: str | None,
    bridge_url: str | None,
    bridge_admin_token: str | None,
    bridge_runtime_resolver: Any,
    http_client: Any,
) -> tuple[int, dict[str, Any]]:
    """Standalone read-only rollback self-check for ``legacy_gws`` ONLY.

    Completely independent of official Calendar MCP or Google OAuth connection availability.
    Verifies:
      1. Running research bridge runtime-info is reachable, reports ``gcal_backend == 'legacy_gws'``,
         and has a non-empty target calendar ID matching ``--calendar-id`` when supplied.
      2. ``POST /internal/tracker-calendar/legacy-gws`` ``health_check`` returns
         ``ok=True``, ``data.calendar_ok=True``, and ``data.backend='legacy_gws'``.
    """
    if bridge_runtime_resolver is not None:
        bridge_info = await bridge_runtime_resolver()
    else:
        bridge_info = await fetch_bridge_tracker_runtime_info(
            bridge_url=bridge_url,
            admin_token=bridge_admin_token,
            http_client=http_client,
        )

    bridge_reachable = isinstance(bridge_info, dict) and bridge_info.get("ok") is True
    bridge_cal_id = (
        str(bridge_info.get("calendar_id") or "").strip() if bridge_reachable else ""
    )
    bridge_gcal_backend = (
        str(bridge_info.get("gcal_backend") or "").strip() if bridge_reachable else ""
    )
    cli_cal_id = str(expected_calendar_id or "").strip()
    calendar_ok_match = bool(bridge_cal_id and (not cli_cal_id or cli_cal_id == bridge_cal_id))
    backend_is_legacy = bridge_reachable and bridge_gcal_backend == "legacy_gws"

    checks: list[dict[str, Any]] = []
    if not bridge_reachable:
        checks.append(
            _make_check(
                "bridge_legacy_runtime",
                "failed",
                "运行中研究桥 runtime-info 不可达，无法完成 legacy_gws 回退自检",
                bridge_reachable=False,
            )
        )
    elif not backend_is_legacy:
        checks.append(
            _make_check(
                "bridge_legacy_runtime",
                "failed",
                f"研究桥当前通道为 {bridge_gcal_backend or '<unset>'}，期望为 legacy_gws",
                bridge_reachable=True,
                bridge_gcal_backend=bridge_gcal_backend,
            )
        )
    elif not calendar_ok_match:
        checks.append(
            _make_check(
                "bridge_legacy_runtime",
                "failed",
                "研究桥目标子日历未配置或与 --calendar-id 不一致",
                bridge_reachable=True,
                bridge_gcal_backend=bridge_gcal_backend,
                calendar_id_matched=False,
            )
        )
    else:
        checks.append(
            _make_check(
                "bridge_legacy_runtime",
                "passed",
                "运行中研究桥可达，当前通道已切回 legacy_gws 且目标子日历就绪",
                bridge_reachable=True,
                bridge_gcal_backend="legacy_gws",
                calendar_id_matched=True,
            )
        )

    legacy_payload = await fetch_bridge_legacy_gws_health(
        bridge_url=bridge_url,
        admin_token=bridge_admin_token,
        http_client=http_client,
    )
    legacy_health_ok = (
        isinstance(legacy_payload, Mapping)
        and legacy_payload.get("ok") is True
        and isinstance(legacy_payload.get("data"), Mapping)
        and legacy_payload["data"].get("calendar_ok") is True
        and legacy_payload["data"].get("backend") == "legacy_gws"
    )
    legacy_health_result = {
        "ok": legacy_health_ok,
        "status": legacy_payload.get("status") if isinstance(legacy_payload, Mapping) else None,
        "backend": (
            legacy_payload["data"].get("backend")
            if isinstance(legacy_payload, Mapping)
            and isinstance(legacy_payload.get("data"), Mapping)
            else None
        ),
    }
    checks.append(
        _make_check(
            "legacy_gws_health_check",
            "passed" if legacy_health_ok else "failed",
            "回退通道 legacy_gws health_check (list_events limit=1) 通过"
            if legacy_health_ok
            else "回退通道 legacy_gws health_check 未通过",
        )
    )

    overall_ok = (
        bridge_reachable
        and backend_is_legacy
        and calendar_ok_match
        and legacy_health_ok
        and all(c["ok"] for c in checks)
    )
    return (0 if overall_ok else 1), {
        "ok": overall_ok,
        "command": "prod-readonly-check",
        "mode": "legacy_only",
        "readonly": True,
        "bridge_reachable": bridge_reachable,
        "bridge_gcal_backend": bridge_gcal_backend,
        "calendar_hint": _mask_calendar_id(bridge_cal_id),
        "legacy_gws_health_check": legacy_health_result,
        "official_mcp": {
            "status": "skipped",
            "reason": "回退自检模式（--legacy-only）仅核验 legacy_gws 通道，独立于官方 MCP 可用性",
        },
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# Stage B1: ALWAYS-READONLY production check (prod-readonly-check / calendar)
# ---------------------------------------------------------------------------


async def run_prod_readonly_check(
    *,
    owner_id: str,
    expected_calendar_id: str | None = None,
    bridge_url: str | None = None,
    bridge_admin_token: str | None = None,
    bridge_runtime_resolver: Any = None,
    http_client: Any = None,
    google_client: Any = None,
    oauth_client: Any = None,
    now_et: datetime | None = None,
    require_write: bool = False,
    check_legacy_health: bool = False,
    legacy_only: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Probe ① Stage B1: ALWAYS strictly read-only production check.

    Never creates or deletes any calendar event.
    When ``legacy_only=True``, runs a standalone read-only rollback self-check for
    ``legacy_gws`` without touching official Calendar MCP or OAuth state.
    Otherwise validates:
      1. Running research bridge account & ``tracker_calendar_id`` match
      2. Official Calendar MCP ``health_check`` (``pageSize=1``, ``timeZone="America/New_York"``)
      3. UTC-bounded EST/EDT ``list_events`` (399d UTC <= 400d cap across DST transitions):
         verifies emitted local ``startTime``/``endTime`` and ``timeZone="America/New_York"``,
         strict raw event structure (id, summary, start, end), and direct page-2 ``pageToken``
         pagination (failing for manual verification when a full first batch lacks a cursor)
      4. Optional ``--require-write`` sign-off check (fails non-zero if write authorization is
         absent, still strictly read-only)
      5. Optional ``--check-legacy-health`` rollback bridge ``health_check``
    """
    if legacy_only:
        if require_write:
            return 1, {
                "ok": False,
                "command": "prod-readonly-check",
                "mode": "legacy_only",
                "readonly": True,
                "error": "conflicting_flags",
                "checks": [
                    _make_check(
                        "cli_flags",
                        "failed",
                        "--legacy-only 仅用于回退至 legacy_gws 后的只读自检，请单独使用",
                    )
                ],
            }
        return await _run_legacy_only_readonly_check(
            expected_calendar_id=expected_calendar_id,
            bridge_url=bridge_url,
            bridge_admin_token=bridge_admin_token,
            bridge_runtime_resolver=bridge_runtime_resolver,
            http_client=http_client,
        )

    from src.dalton.integrations.google_calendar import (
        build_google_list_events_args,
        format_local_datetime_for_tz,
        get_google_calendar_client,
    )
    from src.dalton.integrations.tracker_calendar import (
        TRACKER_GCAL_MAX_WINDOW,
        PinnedTrackerTarget,
        execute_tracker_calendar_official_mcp,
    )

    async with open_probe_db_pool():
        pre_ok, pre = await _run_prod_bridge_precheck(
            command_name="prod-readonly-check",
            owner_id=owner_id,
            expected_calendar_id=expected_calendar_id,
            bridge_url=bridge_url,
            bridge_admin_token=bridge_admin_token,
            bridge_runtime_resolver=bridge_runtime_resolver,
            http_client=http_client,
        )
        if not pre_ok:
            return 1, pre

        db_name = pre["db_name"]
        cleaned_owner = pre["cleaned_owner"]
        conn_row = pre["conn_row"]
        bridge_cal_id = pre["bridge_cal_id"]
        bridge_gcal_backend = pre["bridge_gcal_backend"]
        has_read = pre["has_read"]
        has_write = pre["has_write"]
        connection_status = pre["connection_status"]
        pinned_target = PinnedTrackerTarget(
            oauth_client_id=conn_row.oauth_client_id,
            provider_account_id=conn_row.provider_account_id,
            auth_epoch=conn_row.auth_epoch,
            calendar_id=bridge_cal_id,
        )

        checks: list[dict[str, Any]] = [
            _make_check(
                "bridge_precheck",
                "passed",
                "运行中研究桥可达，属主绑定账号与目标财报子日历均核对一致",
                bridge_reachable=True,
                account_matched=True,
                calendar_id_matched=True,
            ),
            _make_check(
                "owner_read_scope",
                "passed" if has_read else "failed",
                "属主连接已具备 Google 日历只读权限"
                if has_read
                else "属主连接缺少 Google 日历基础只读权限",
            ),
        ]

        ref_now = now_et or datetime.now(_ET)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=_ET)
        else:
            ref_now = ref_now.astimezone(_ET)

        inner_client = google_client or get_google_calendar_client()
        recorder = _RecordingGoogleMCPClient(inner_client)

        # 1. Read-only health_check (pageSize=1, timeZone=America/New_York)
        health_payload, _ = await execute_tracker_calendar_official_mcp(
            owner_id=cleaned_owner,
            operation="health_check",
            arguments={},
            google_client=recorder,
            oauth_client=oauth_client,
            now_et=ref_now,
            pinned_target=pinned_target,
        )
        health_call = recorder.calls[-1] if recorder.calls else None
        health_tz_ok = (
            health_call is not None
            and health_call["tool_name"] == "list_events"
            and health_call["arguments"].get("timeZone") == "America/New_York"
            and health_call["arguments"].get("pageSize") == 1
            and _is_offset_free_local_iso(health_call["arguments"].get("startTime"))
            and _is_offset_free_local_iso(health_call["arguments"].get("endTime"))
        )
        health_schema_ok, _, _, health_schema_reason = _validate_raw_list_events_response(
            health_call["raw_response"] if health_call is not None else None
        )
        health_ok = (
            health_payload.get("ok") is True
            and isinstance(health_payload.get("data"), dict)
            and health_payload["data"].get("calendar_ok") is True
            and health_tz_ok
            and health_schema_ok
        )
        if not health_ok:
            # The executor refuses before any MCP call once the connection left
            # ``connected``, and a refresh hitting ``invalid_grant`` flips it mid-run,
            # so report the row as it stands now rather than the precheck snapshot.
            connection_status = await _current_connection_status(cleaned_owner)
        if health_ok:
            health_reason = "官方 Calendar MCP health_check (pageSize=1, America/New_York) 连通且结构核验通过"
        elif health_payload.get("status") == "elicitation_required":
            health_reason = "官方 Calendar MCP health_check 触发交互确认拦截（请评估启动预案 A）"
        elif connection_status != "connected":
            health_reason = (
                f"官方 Calendar MCP health_check 失败：属主连接状态为 {connection_status}"
                "（needs_reauth 多为属主在 Google 账号里撤权或令牌失效）；请属主在设置页重新连接后重跑"
            )
        elif not health_tz_ok:
            health_reason = "health_check 实际 MCP 请求缺少 America/New_York 本地时间参数或 pageSize=1"
        elif not health_schema_ok:
            health_reason = f"health_check 原始 MCP 响应结构不符合预期（{health_schema_reason}）"
        else:
            health_reason = f"官方 Calendar MCP health_check 失败（status={health_payload.get('status')}）"
        checks.append(
            _make_check(
                "health_check",
                "passed" if health_ok else "failed",
                health_reason,
                operation_status=health_payload.get("status"),
                timezone_verified=health_tz_ok,
                response_schema_ok=health_schema_ok,
            )
        )

        # 2. Read-only UTC-bounded EST/EDT list_events + exact emitted local bounds, strict schema & pagination
        list_start, list_end = _compute_utc_bounded_est_edt_window(ref_now)
        utc_span = list_end.astimezone(UTC) - list_start.astimezone(UTC)
        window_within_cap = timedelta(0) < utc_span <= TRACKER_GCAL_MAX_WINDOW
        spans_est_edt, offsets_covered = _window_spans_est_and_edt(list_start, list_end)
        expected_local_start = format_local_datetime_for_tz(
            list_start.isoformat(), "America/New_York"
        )
        expected_local_end = format_local_datetime_for_tz(
            list_end.isoformat(), "America/New_York"
        )

        calls_before_list = len(recorder.calls)
        list_payload, _ = await execute_tracker_calendar_official_mcp(
            owner_id=cleaned_owner,
            operation="list_events",
            arguments={
                "time_min": list_start.isoformat(),
                "time_max": list_end.isoformat(),
                "limit": B1_FIRST_PAGE_LIMIT,
            },
            google_client=recorder,
            oauth_client=oauth_client,
            now_et=ref_now,
            pinned_target=pinned_target,
        )
        list_calls = recorder.calls[calls_before_list:]
        first_call = list_calls[0] if list_calls else None
        mcp_tz_verified = (
            first_call is not None
            and first_call["tool_name"] == "list_events"
            and first_call["arguments"].get("timeZone") == "America/New_York"
            and first_call["arguments"].get("orderBy") == "startTime"
            and first_call["arguments"].get("startTime") == expected_local_start
            and first_call["arguments"].get("endTime") == expected_local_end
            and _is_offset_free_local_iso(first_call["arguments"].get("startTime"))
            and _is_offset_free_local_iso(first_call["arguments"].get("endTime"))
        )
        schema_ok = bool(list_calls)
        schema_reason = "no_mcp_call"
        first_page_count = 0
        first_next_token: str | None = None
        for idx, lc in enumerate(list_calls):
            ok_i, cnt_i, nxt_i, rsn_i = _validate_raw_list_events_response(lc["raw_response"])
            if idx == 0:
                first_page_count = cnt_i
                first_next_token = nxt_i
            if not ok_i:
                schema_ok = False
                schema_reason = rsn_i
                break

        # Pagination verification (Item 8): when first batch hits limit (10) or returns
        # nextPageToken, verify page 2 directly using the first response's nextPageToken!
        pagination_checked = False
        pagination_ok = True
        pagination_reason = "首批不足 10 条且无 nextPageToken，无需翻页"
        needs_page2 = (
            list_payload.get("ok") is True
            and schema_ok
            and (
                first_next_token is not None
                or first_page_count >= B1_FIRST_PAGE_LIMIT
                or bool(
                    isinstance(list_payload.get("data"), dict)
                    and list_payload["data"].get("truncated")
                )
            )
        )
        if needs_page2:
            pagination_checked = True
            already_paged = any(
                bool(c["arguments"].get("pageToken")) for c in list_calls[1:]
            )
            if already_paged:
                pagination_ok = True
                pagination_reason = "已验证携带 pageToken 的第二页翻页请求与响应结构"
            elif first_next_token is not None:
                # Directly request page 2 using the exact cursor returned by page 1
                # (same pageSize and window, avoiding cursor invalidation from resizing).
                try:
                    fresh_p2, tok_rsn = await _acquire_pinned_probe_token(
                        owner_id=cleaned_owner,
                        pinned_target=pinned_target,
                        oauth_client=oauth_client,
                    )
                    if fresh_p2 is None:
                        pagination_ok = False
                        pagination_reason = f"第二页翻页前目标连接或子日历核对未通过（{tok_rsn}）"
                    else:
                        p2_args = build_google_list_events_args(
                            calendar_id=bridge_cal_id,
                            time_min=list_start.isoformat(),
                            time_max=list_end.isoformat(),
                            tz_name="America/New_York",
                            limit=B1_FIRST_PAGE_LIMIT,
                            page_token=first_next_token,
                        )
                        raw_p2 = await recorder.call_mcp_tool(
                            access_token=fresh_p2.access_token,
                            tool_name="list_events",
                            arguments=p2_args,
                        )
                        p2_call = recorder.calls[-1]
                        p2_schema_ok, _, _, p2_schema_rsn = _validate_raw_list_events_response(raw_p2)
                        p2_args_ok = (
                            p2_call["arguments"].get("pageToken") == first_next_token
                            and p2_call["arguments"].get("timeZone") == "America/New_York"
                            and p2_call["arguments"].get("startTime") == expected_local_start
                            and p2_call["arguments"].get("endTime") == expected_local_end
                        )
                        pagination_ok = p2_schema_ok and p2_args_ok
                        pagination_reason = (
                            "首批返回 nextPageToken，已直接携带首个游标完成第二页翻页与结构核验"
                            if pagination_ok
                            else f"第二页翻页校验未通过（{p2_schema_rsn}）"
                        )
                except Exception as exc:
                    pagination_ok = False
                    pagination_reason = f"携带首个游标请求第二页异常：{type(exc).__name__}"
            else:
                # Full first batch without nextPageToken: fail closed and require manual check
                # (do NOT re-query with limit=11 and mark passed).
                pagination_ok = False
                pagination_reason = (
                    f"首批返回满额 {first_page_count} 条且缺少 nextPageToken，无法确认是否存在后续页；"
                    "验收未通过，请人工核对目标子日历实际日程总数与上游翻页行为"
                )

        list_ok = (
            list_payload.get("ok") is True
            and window_within_cap
            and spans_est_edt
            and mcp_tz_verified
            and schema_ok
            and pagination_ok
        )
        event_count = (
            int(list_payload["data"].get("event_count", 0))
            if list_payload.get("ok") is True and isinstance(list_payload.get("data"), dict)
            else 0
        )
        if list_ok:
            list_reason = (
                f"UTC {B1_UTC_WINDOW_DAYS} 天（<=400 天上限）America/New_York list_events 连通、"
                f"请求时区、响应结构与翻页均通过（偏移 {offsets_covered}，首批 {event_count} 条）"
            )
        elif list_payload.get("status") == "elicitation_required":
            list_reason = "官方 Calendar MCP list_events 触发交互确认拦截（请评估启动预案 A）"
        elif not window_within_cap:
            list_reason = "查询时窗超过执行器 400 天 UTC 上限"
        elif not spans_est_edt:
            list_reason = f"查询窗口未同时覆盖 EST/EDT 偏移（{offsets_covered}）"
        elif not mcp_tz_verified:
            list_reason = "实际 MCP list_events 请求未按契约传入 America/New_York 与精确本地起止时间"
        elif not schema_ok:
            list_reason = f"实际 MCP list_events 响应结构缺少关键字段（{schema_reason}）"
        elif not pagination_ok:
            list_reason = pagination_reason
        else:
            list_reason = f"list_events 失败（status={list_payload.get('status')}）"
        checks.append(
            _make_check(
                "list_events_400d_est_edt",
                "passed" if list_ok else "failed",
                list_reason,
                event_count=event_count,
                utc_window_hours=int(utc_span.total_seconds() // 3600),
                window_within_cap=window_within_cap,
                spans_est_and_edt=spans_est_edt,
                offsets_covered=offsets_covered,
                mcp_timezone_verified=mcp_tz_verified,
                response_schema_ok=schema_ok,
                pagination_checked=pagination_checked,
                pagination_ok=pagination_ok,
                pagination_reason=pagination_reason,
            )
        )

        # 3. Read-only contract: NEVER create, delete, or reconcile events in prod-readonly-check!
        write_gate_ok = True
        if require_write:
            write_gate_ok = bool(has_write)
            checks.append(
                _make_check(
                    "owner_write_authorized",
                    "passed" if write_gate_ok else "failed",
                    "属主已显式获授财报日历写入权限（只读核验未写入生产；请运行 prod-write-roundtrip 执行 B2 往返）"
                    if write_gate_ok
                    else "财报日历属主尚未显式授予写入权限，切流签核未通过（请先在设置页授权后再执行 prod-write-roundtrip）",
                )
            )
        write_roundtrip = {
            "status": "skipped",
            "reason": READONLY_SKIP_REASON,
        }

        # 4. Optional legacy_gws rollback health_check parity
        legacy_health_result: dict[str, Any] | None = None
        legacy_health_ok = True
        if check_legacy_health:
            legacy_payload = await fetch_bridge_legacy_gws_health(
                bridge_url=bridge_url,
                admin_token=bridge_admin_token,
                http_client=http_client,
            )
            legacy_health_ok = (
                isinstance(legacy_payload, Mapping)
                and legacy_payload.get("ok") is True
                and isinstance(legacy_payload.get("data"), Mapping)
                and legacy_payload["data"].get("calendar_ok") is True
                and legacy_payload["data"].get("backend") == "legacy_gws"
            )
            legacy_health_result = {
                "ok": legacy_health_ok,
                "status": legacy_payload.get("status") if isinstance(legacy_payload, Mapping) else None,
                "backend": (
                    legacy_payload["data"].get("backend")
                    if isinstance(legacy_payload, Mapping)
                    and isinstance(legacy_payload.get("data"), Mapping)
                    else None
                ),
            }
            checks.append(
                _make_check(
                    "legacy_gws_health_check",
                    "passed" if legacy_health_ok else "failed",
                    "回退通道 legacy_gws health_check (list_events limit=1) 通过"
                    if legacy_health_ok
                    else "回退通道 legacy_gws health_check 未通过",
                )
            )

        overall_ok = (
            has_read
            and health_ok
            and list_ok
            and write_gate_ok
            and legacy_health_ok
            and all(c["ok"] for c in checks)
        )
        out_payload: dict[str, Any] = {
            "ok": overall_ok,
            "command": "prod-readonly-check",
            "readonly": True,
            "database_name": db_name,
            "owner_id": cleaned_owner,
            "provider_account_bound": bool(conn_row.provider_account_id),
            "connection_status": connection_status,
            "auth_epoch": conn_row.auth_epoch,
            "bridge_reachable": True,
            "bridge_gcal_backend": bridge_gcal_backend,
            "account_matched": True,
            "calendar_id_matched": True,
            "has_read_scope": has_read,
            "has_write_scope": has_write,
            "health_check": {
                "ok": health_ok,
                "status": health_payload.get("status"),
                "backend": (
                    health_payload["data"].get("backend")
                    if isinstance(health_payload.get("data"), dict)
                    else None
                ),
                "timezone_verified": health_tz_ok,
                "response_schema_ok": health_schema_ok,
            },
            "list_events_400d": {
                "ok": list_ok,
                "event_count": event_count,
                "status": list_payload.get("status"),
                "utc_window_hours": int(utc_span.total_seconds() // 3600),
                "window_within_cap": window_within_cap,
                "spans_est_and_edt": spans_est_edt,
                "offsets_covered": offsets_covered,
                "mcp_timezone_verified": mcp_tz_verified,
                "response_schema_ok": schema_ok,
                "pagination_checked": pagination_checked,
                "pagination_ok": pagination_ok,
            },
            "write_roundtrip": write_roundtrip,
            "checks": checks,
        }
        if legacy_health_result is not None:
            out_payload["legacy_gws_health_check"] = legacy_health_result
        return (0 if overall_ok else 1), out_payload


# ---------------------------------------------------------------------------
# Stage B2: Explicit scoped [PROBE-<uuid>] write round-trip (prod-write-roundtrip)
# ---------------------------------------------------------------------------


@dataclass
class _ProbeEventRecord:
    label: str
    probe_token: str
    probe_tag: str
    expected_desc_marker: str
    calendar_id: str
    calendar_hint: str
    event_id: str = ""
    verified_event_ids: list[str] = field(default_factory=list)
    create_attempted: bool = False
    create_uncertain: bool = False
    verified_id: bool = False
    delete_confirmed_gone: bool = False
    last_status: str = ""


async def _readback_verify_probe_event(
    *,
    owner_id: str,
    pinned_target: Any,
    event_id: str,
    probe_tag: str,
    expected_desc_marker: str,
    google_client: Any,
    oauth_client: Any,
) -> tuple[bool, str]:
    """Read back an event by ID on the PINNED ``calendar_id`` and verify its exact event ID,
    probe marker, description marker, and ``is_tracker_event`` signature BEFORE permitting deletion.
    """
    from src.dalton.integrations.google_calendar import (
        GoogleCalendarAPIError,
        get_google_calendar_client,
    )
    from src.dalton.integrations.tracker_calendar import _extract_mcp_single_event, is_tracker_event

    eid = str(event_id or "").strip()
    if not eid:
        return False, "empty_event_id"

    fresh, tok_rsn = await _acquire_pinned_probe_token(
        owner_id=owner_id,
        pinned_target=pinned_target,
        oauth_client=oauth_client,
    )
    if fresh is None:
        return False, tok_rsn

    try:
        eff_google = google_client or get_google_calendar_client()
        raw = await eff_google.call_mcp_tool(
            access_token=fresh.access_token,
            tool_name="get_event",
            arguments={"calendarId": pinned_target.calendar_id, "eventId": eid},
        )
    except GoogleCalendarAPIError as exc:
        if exc.status_code in (404, 410) or str(exc.error_code) in ("404", "410"):
            return False, "not_found"
        return False, f"get_event_error:{exc.status_code or exc.error_code or 'api'}"
    except Exception as exc:
        return False, f"get_event_exception:{type(exc).__name__}"

    ev = _extract_mcp_single_event(raw) if isinstance(raw, Mapping) else None
    if not isinstance(ev, Mapping):
        return False, "invalid_get_event_response"
    actual_id = str(ev.get("id") or ev.get("eventId") or "").strip()
    if actual_id != eid:
        return False, "event_id_mismatch"
    if str(ev.get("status") or "").strip().lower() == "cancelled":
        return False, "cancelled"
    summary = str(ev.get("summary") or "")
    desc = str(ev.get("description") or "")
    if probe_tag not in summary:
        return False, "probe_tag_mismatch"
    if expected_desc_marker and expected_desc_marker not in desc:
        return False, "description_marker_mismatch"
    if not is_tracker_event(ev):
        return False, "not_tracker_event"
    return True, "verified"


async def _recover_probe_event_ids_by_marker(
    *,
    owner_id: str,
    pinned_target: Any,
    probe_token: str,
    probe_tag: str,
    window_start: str,
    window_end: str,
    google_client: Any,
    oauth_client: Any,
    max_pages: int = B2_RECOVERY_MAX_PAGES,
) -> tuple[bool, list[str], bool]:
    """Paginate ``list_events`` directly on the PINNED ``calendar_id`` to find ALL exact matches
    for ``probe_tag`` & ``is_tracker_event``, explicitly surfacing truncation.

    Returns ``(search_complete, matched_ids, truncated)``.
    ``search_complete`` is False whenever target pinning fails, any page fails, returns invalid
    schema, or is truncated.
    """
    from src.dalton.integrations.google_calendar import (
        build_google_list_events_args,
        get_google_calendar_client,
    )
    from src.dalton.integrations.tracker_calendar import is_tracker_event

    fresh, _ = await _acquire_pinned_probe_token(
        owner_id=owner_id,
        pinned_target=pinned_target,
        oauth_client=oauth_client,
    )
    if fresh is None:
        return False, [], False

    eff_google = google_client or get_google_calendar_client()
    matched: list[str] = []
    seen: set[str] = set()
    page_token: str | None = None
    truncated = False

    for _ in range(max_pages):
        mcp_args = build_google_list_events_args(
            calendar_id=pinned_target.calendar_id,
            time_min=window_start,
            time_max=window_end,
            tz_name="America/New_York",
            query=probe_token,
            limit=B2_RECOVERY_PAGE_SIZE,
            page_token=page_token,
        )
        try:
            raw_res = await eff_google.call_mcp_tool(
                access_token=fresh.access_token,
                tool_name="list_events",
                arguments=mcp_args,
            )
        except Exception:
            return False, matched, False

        ok_schema, _, next_token, _ = _validate_raw_list_events_response(raw_res)
        if not ok_schema:
            return False, matched, False
        raw_items = raw_res.get("events") if "events" in raw_res else raw_res.get("items")
        assert isinstance(raw_items, list)
        for ev in raw_items:
            eid = str(ev.get("id") or ev.get("eventId") or "").strip()
            summary = str(ev.get("summary") or "")
            if eid and probe_tag in summary and is_tracker_event(ev):
                if eid not in seen:
                    seen.add(eid)
                    matched.append(eid)
        if not next_token:
            break
        page_token = next_token
    else:
        if page_token:
            truncated = True

    return (not truncated), matched, truncated


async def _confirm_probe_events_gone(
    *,
    owner_id: str,
    pinned_target: Any,
    event_ids: Sequence[str],
    probe_token: str,
    probe_tag: str,
    window_start: str,
    window_end: str,
    google_client: Any,
    oauth_client: Any,
) -> tuple[bool, str]:
    """Confirm ALL deleted event IDs are gone via BOTH explicit HTTP 404/410 on ``get_event``
    AND a complete, non-truncated paginated ``list_events`` read-back returning 0 hits.

    Any non-404/410 ``get_event`` response (including ``status == 'cancelled'`` or a different
    returned event ID) is rejected as anomalous/unconfirmed.
    """
    from src.dalton.integrations.google_calendar import (
        GoogleCalendarAPIError,
        get_google_calendar_client,
    )
    from src.dalton.integrations.tracker_calendar import _extract_mcp_single_event

    fresh, tok_rsn = await _acquire_pinned_probe_token(
        owner_id=owner_id,
        pinned_target=pinned_target,
        oauth_client=oauth_client,
    )
    if fresh is None:
        return False, tok_rsn

    eff_google = google_client or get_google_calendar_client()

    # 1. Verify each deleted ID individually via get_event on pinned calendar_id:
    #    ONLY explicit 404 / 410 counts as deleted!
    for eid in event_ids:
        cleaned = str(eid or "").strip()
        if not cleaned:
            continue
        try:
            raw = await eff_google.call_mcp_tool(
                access_token=fresh.access_token,
                tool_name="get_event",
                arguments={"calendarId": pinned_target.calendar_id, "eventId": cleaned},
            )
        except GoogleCalendarAPIError as exc:
            if exc.status_code in (404, 410) or str(exc.error_code) in ("404", "410"):
                continue
            return False, f"get_event_error:{exc.status_code or exc.error_code or 'api'}"
        except Exception as exc:
            return False, f"get_event_exception:{type(exc).__name__}"

        ev = _extract_mcp_single_event(raw) if isinstance(raw, Mapping) else None
        if not isinstance(ev, Mapping):
            return False, "invalid_get_event_response"
        actual_id = str(ev.get("id") or ev.get("eventId") or "").strip()
        if actual_id != cleaned:
            return False, "get_event_id_mismatch"
        if str(ev.get("status") or "").strip().lower() == "cancelled":
            return False, "cancelled_not_404_410"
        return False, "still_present_in_get_event"

    # 2. Full paginated list_events read-back confirming 0 remaining hits & zero truncation
    search_complete, remaining_ids, truncated = await _recover_probe_event_ids_by_marker(
        owner_id=owner_id,
        pinned_target=pinned_target,
        probe_token=probe_token,
        probe_tag=probe_tag,
        window_start=window_start,
        window_end=window_end,
        google_client=google_client,
        oauth_client=oauth_client,
    )
    if truncated:
        return False, "readback_list_truncated"
    if not search_complete:
        return False, "readback_list_failed"
    if remaining_ids:
        return False, "still_present_in_list_events"
    return True, "confirmed_gone"


async def run_prod_write_roundtrip(
    *,
    owner_id: str,
    expected_calendar_id: str | None = None,
    bridge_url: str | None = None,
    bridge_admin_token: str | None = None,
    bridge_runtime_resolver: Any = None,
    http_client: Any = None,
    google_client: Any = None,
    oauth_client: Any = None,
    now_et: datetime | None = None,
    bridge_get_event_fn: Any = None,
    uncertain_create_readback_attempts: int = B2_UNCERTAIN_CREATE_READBACK_ATTEMPTS,
    uncertain_create_retry_delay_s: float = B2_UNCERTAIN_CREATE_RETRY_DELAY_S,
) -> tuple[int, dict[str, Any]]:
    """Probe ① Stage B2: explicit scoped ``[PROBE-<uuid>]`` write round-trip.

    Guarantees:
      - Requires explicit owner write authorization (exits non-zero if missing).
      - Pins the precheck-verified connection identity, ``auth_epoch``, and target
        sub-calendar and passes ``pinned_target`` explicitly to the executor on EVERY
        create, delete, and read-back step (refusing execution if the active connection
        or sub-calendar changes mid-roundtrip).
      - Creates canonical marker + TWO SEPARATE legacy-marker events (``"Scanned "`` and
        ``"扫描日期："``) ALL through the SAME ``execute_tracker_calendar_official_mcp``
        executor.
      - Performs full paginated marker recovery and ``get_event`` read-back verification
        of EVERY hit for ALL three samples before deletion.
      - On create timeout / uncertainty, performs bounded repeated read-backs before
        concluding "not created" (and still exits non-zero).
      - Cross-channel read-back goes through the running research bridge's restricted
        ``gws`` subprocess (never spawning ``gws`` directly in the current shell).
      - Confirms every deleted event is gone via explicit HTTP 404/410 on ``get_event``
        plus complete paginated ``list_events``; rejects mismatched returned IDs or
        non-404/410 responses; exits non-zero with sanitized ``recovery_info`` whenever
        any step is uncertain.
    """
    from src.dalton.integrations.tracker_calendar import (
        TRACKER_GCAL_MARKER,
        PinnedTrackerTarget,
        execute_tracker_calendar_official_mcp,
    )

    async with open_probe_db_pool():
        pre_ok, pre = await _run_prod_bridge_precheck(
            command_name="prod-write-roundtrip",
            owner_id=owner_id,
            expected_calendar_id=expected_calendar_id,
            bridge_url=bridge_url,
            bridge_admin_token=bridge_admin_token,
            bridge_runtime_resolver=bridge_runtime_resolver,
            http_client=http_client,
        )
        if not pre_ok:
            return 1, pre

        db_name = pre["db_name"]
        cleaned_owner = pre["cleaned_owner"]
        conn_row = pre["conn_row"]
        bridge_cal_id = pre["bridge_cal_id"]
        bridge_gcal_backend = pre["bridge_gcal_backend"]
        has_read = pre["has_read"]
        has_write = pre["has_write"]
        cal_hint = _mask_calendar_id(bridge_cal_id)
        pinned_target = PinnedTrackerTarget(
            oauth_client_id=conn_row.oauth_client_id,
            provider_account_id=conn_row.provider_account_id,
            auth_epoch=conn_row.auth_epoch,
            calendar_id=bridge_cal_id,
        )

        checks: list[dict[str, Any]] = [
            _make_check(
                "bridge_precheck",
                "passed",
                "运行中研究桥可达，属主绑定账号与目标财报子日历均核对一致",
                bridge_reachable=True,
                account_matched=True,
                calendar_id_matched=True,
            ),
            _make_check(
                "owner_read_scope",
                "passed" if has_read else "failed",
                "属主连接已具备 Google 日历只读权限"
                if has_read
                else "属主连接缺少 Google 日历基础只读权限",
            ),
        ]

        if not has_write:
            missing_reason = (
                "财报日历属主尚未显式授予日历写入权限，请在「设置 → 集成 → Google 日历」"
                "额外授予财报日历写入权限后再运行 prod-write-roundtrip"
            )
            checks.append(_make_check("owner_write_authorized", "failed", missing_reason))
            return 1, {
                "ok": False,
                "command": "prod-write-roundtrip",
                "database_name": db_name,
                "owner_id": cleaned_owner,
                "calendar_hint": cal_hint,
                "has_read_scope": has_read,
                "has_write_scope": False,
                "error": "tracker_calendar_write_scope_missing",
                "checks": checks,
            }

        checks.append(
            _make_check(
                "owner_write_authorized",
                "passed",
                "属主连接已显式获授财报日历写入权限",
            )
        )

        ref_now = now_et or datetime.now(_ET)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=_ET)
        else:
            ref_now = ref_now.astimezone(_ET)

        run_hex = uuid4().hex[:10]
        probe_day = (ref_now.date() + timedelta(days=2)).isoformat()
        window_start = f"{(ref_now.date() + timedelta(days=1)).isoformat()}T00:00:00Z"
        window_end = f"{(ref_now.date() + timedelta(days=4)).isoformat()}T23:59:59Z"

        # Record unique markers & fixed target calendar BEFORE any create call (Item 5)
        rec_new = _ProbeEventRecord(
            label="new_marker",
            probe_token=f"PROBE-{run_hex}-NEW",
            probe_tag=f"[PROBE-{run_hex}-NEW]",
            expected_desc_marker=TRACKER_GCAL_MARKER,
            calendar_id=bridge_cal_id,
            calendar_hint=cal_hint,
        )
        rec_legacy_en = _ProbeEventRecord(
            label="legacy_scanned_en",
            probe_token=f"PROBE-{run_hex}-LEN",
            probe_tag=f"[PROBE-{run_hex}-LEN]",
            expected_desc_marker="Scanned ",
            calendar_id=bridge_cal_id,
            calendar_hint=cal_hint,
        )
        rec_legacy_zh = _ProbeEventRecord(
            label="legacy_scanned_zh",
            probe_token=f"PROBE-{run_hex}-LZH",
            probe_tag=f"[PROBE-{run_hex}-LZH]",
            expected_desc_marker="扫描日期：",
            calendar_id=bridge_cal_id,
            calendar_hint=cal_hint,
        )
        all_records = [rec_new, rec_legacy_en, rec_legacy_zh]

        eff_attempts = max(1, int(uncertain_create_readback_attempts))
        eff_delay = max(0.0, float(uncertain_create_retry_delay_s))

        def _record_verified_id(rec: _ProbeEventRecord, eid: str) -> None:
            if eid not in rec.verified_event_ids:
                rec.verified_event_ids.append(eid)
            if not rec.event_id:
                rec.event_id = eid
            rec.verified_id = True

        async def _discover_and_verify_all_hits(
            rec: _ProbeEventRecord, *, attempts: int = 1
        ) -> tuple[bool, list[str], str]:
            """Run bounded paginated marker recovery and verify EVERY candidate via ``get_event``."""
            for attempt in range(max(1, attempts)):
                complete, found_ids, truncated = await _recover_probe_event_ids_by_marker(
                    owner_id=cleaned_owner,
                    pinned_target=pinned_target,
                    probe_token=rec.probe_token,
                    probe_tag=rec.probe_tag,
                    window_start=window_start,
                    window_end=window_end,
                    google_client=google_client,
                    oauth_client=oauth_client,
                )
                if truncated:
                    rec.last_status = "recovery_search_truncated"
                    return False, [], "按标记找回时发生翻页截断，无法确认是否存在残留"
                if not complete:
                    rec.last_status = "recovery_search_failed"
                    return False, [], "按完整标记检索失败或固定目标已变更，无法确认是否存在残留"
                if found_ids:
                    verified_hits: list[str] = []
                    for cid in found_ids:
                        v_ok, v_rsn = await _readback_verify_probe_event(
                            owner_id=cleaned_owner,
                            pinned_target=pinned_target,
                            event_id=cid,
                            probe_tag=rec.probe_tag,
                            expected_desc_marker=rec.expected_desc_marker,
                            google_client=google_client,
                            oauth_client=oauth_client,
                        )
                        if v_ok:
                            _record_verified_id(rec, cid)
                            verified_hits.append(cid)
                        elif v_rsn != "not_found":
                            rec.last_status = f"readback_verify_failed:{v_rsn}"
                            return False, verified_hits, f"命中事件读回核对未通过（{v_rsn}）"
                    if verified_hits:
                        return True, verified_hits, "recovered_and_verified"
                if attempt + 1 < max(1, attempts) and eff_delay > 0:
                    await asyncio.sleep(eff_delay)
            return True, [], "not_found_after_bounded_readbacks"

        async def _verify_and_delete_all(rec: _ProbeEventRecord) -> tuple[bool, str]:
            """Always run full paginated marker recovery + per-hit ``get_event`` verification
            for every sample (canonical, legacy EN, legacy ZH, and cleanup retries), delete
            ALL readback-verified event IDs through the pinned executor, and confirm
            disappearance via explicit 404/410 on ``get_event`` + paginated ``list_events``.
            """
            attempts = eff_attempts if (rec.create_uncertain and not rec.verified_event_ids) else 1
            disc_ok, _, disc_rsn = await _discover_and_verify_all_hits(
                rec, attempts=attempts
            )
            if not disc_ok:
                return False, disc_rsn
            if not rec.verified_event_ids:
                if rec.create_uncertain:
                    rec.delete_confirmed_gone = True
                    rec.last_status = f"not_created_after_{attempts}_readbacks"
                    return True, f"经 {attempts} 次完整读回核验确认未创建临时日程"
                rec.last_status = "unverified_event_id"
                return False, "事件 ID 未通过读回标记核对，已拒绝删除"

            if not rec.verified_id or not rec.verified_event_ids:
                rec.last_status = "unverified_event_id"
                return False, "事件 ID 未通过读回标记核对，已拒绝删除"

            # Delete EVERY readback-verified event ID through the SAME pinned official MCP executor
            for eid in list(rec.verified_event_ids):
                del_payload, del_cal = await execute_tracker_calendar_official_mcp(
                    owner_id=cleaned_owner,
                    operation="delete_event",
                    arguments={"event_id": eid},
                    google_client=google_client,
                    oauth_client=oauth_client,
                    now_et=ref_now,
                    pinned_target=pinned_target,
                    expected_summary_marker=rec.probe_tag,
                    expected_description_marker=rec.expected_desc_marker,
                )
                del_status = str(del_payload.get("status") or "")
                if del_status == "connection_changed":
                    rec.last_status = "connection_changed_during_delete"
                    return False, "删除前复核发现财报日历连接已变化，已拒绝删除"
                if del_status == "pinned_target_mismatch":
                    rec.last_status = "pinned_target_mismatch_during_delete"
                    return False, "删除前固定目标（连接、授权代次或子日历）已发生变化，已拒绝删除"
                if del_cal and del_cal != rec.calendar_id:
                    rec.last_status = "target_calendar_changed_during_delete"
                    return False, "删除阶段目标子日历发生变化，结果不确定"
                if del_payload.get("ok") is not True and del_status != "event_not_found":
                    rec.last_status = f"delete_failed:{del_status}"
                    return False, f"删除失败（status={del_status}）"

            gone_ok, gone_rsn = await _confirm_probe_events_gone(
                owner_id=cleaned_owner,
                pinned_target=pinned_target,
                event_ids=rec.verified_event_ids,
                probe_token=rec.probe_token,
                probe_tag=rec.probe_tag,
                window_start=window_start,
                window_end=window_end,
                google_client=google_client,
                oauth_client=oauth_client,
            )
            if not gone_ok:
                rec.last_status = f"still_present_or_uncertain:{gone_rsn}"
                return False, f"删除后读回核验未确认彻底消失（{gone_rsn}）"
            rec.delete_confirmed_gone = True
            rec.last_status = "deleted_and_confirmed_gone"
            return True, f"已删除 {len(rec.verified_event_ids)} 条核对过的测试日程并经读回确认彻底消失"

        create_ok = False
        list_query_ok = False
        bridge_readback_ok = False
        delete_new_ok = False
        legacy_en_delete_ok = False
        legacy_zh_delete_ok = False

        try:
            # B2.1: Create canonical-marker event via pinned official MCP executor, then READ BACK by ID!
            rec_new.create_attempted = True
            try:
                insert_payload, insert_cal = await execute_tracker_calendar_official_mcp(
                    owner_id=cleaned_owner,
                    operation="insert_event",
                    arguments={
                        "summary": f"Dalton Probe (PROBE) Earnings — {rec_new.probe_tag} [BMO]",
                        "description": f"https://probe.local/{rec_new.probe_tag}",
                        "start": {"dateTime": f"{probe_day}T08:00:00", "timeZone": "America/New_York"},
                        "end": {"dateTime": f"{probe_day}T08:30:00", "timeZone": "America/New_York"},
                    },
                    google_client=google_client,
                    oauth_client=oauth_client,
                    now_et=ref_now,
                    pinned_target=pinned_target,
                )
            except Exception as exc:
                insert_payload = {"ok": False, "status": f"exception:{type(exc).__name__}"}
                insert_cal = ""
                rec_new.create_uncertain = True

            created = insert_payload.get("data") if insert_payload.get("ok") is True else None
            raw_cid = str(created.get("id") or "").strip() if isinstance(created, Mapping) else ""
            if raw_cid and (not insert_cal or insert_cal == rec_new.calendar_id):
                rb_ok, rb_rsn = await _readback_verify_probe_event(
                    owner_id=cleaned_owner,
                    pinned_target=pinned_target,
                    event_id=raw_cid,
                    probe_tag=rec_new.probe_tag,
                    expected_desc_marker=rec_new.expected_desc_marker,
                    google_client=google_client,
                    oauth_client=oauth_client,
                )
                if rb_ok:
                    _record_verified_id(rec_new, raw_cid)
                    create_ok = True
                    create_reason = (
                        f"已通过官方 MCP 创建限定测试日程 {rec_new.probe_tag} 并经 get_event 读回核对一致"
                    )
                else:
                    rec_new.create_uncertain = True
                    create_reason = f"创建返回 ID 经 get_event 读回核对未通过（{rb_rsn}），拒绝按未核对 ID 删除"
            else:
                rec_new.create_uncertain = True
                if insert_payload.get("status") == "elicitation_required":
                    create_reason = "官方 MCP create_event 触发交互确认拦截（请评估启动预案 A）"
                elif insert_payload.get("status") == "pinned_target_mismatch":
                    create_reason = "创建前固定目标（连接、授权代次或子日历）已发生变化，执行器已拒绝写入"
                else:
                    create_reason = (
                        f"创建限定测试日程失败或结果不明（status={insert_payload.get('status')}）"
                    )

            checks.append(
                _make_check(
                    "write_roundtrip_create",
                    "passed" if create_ok else "failed",
                    create_reason,
                    probe_tag=rec_new.probe_tag,
                    calendar_hint=cal_hint,
                    readback_verified=rec_new.verified_id,
                )
            )

            # B2.2: Paginated list_events(fullText) match on pinned target calendar
            if create_ok and rec_new.event_id:
                ok_q, found_q, trunc_q = await _recover_probe_event_ids_by_marker(
                    owner_id=cleaned_owner,
                    pinned_target=pinned_target,
                    probe_token=rec_new.probe_token,
                    probe_tag=rec_new.probe_tag,
                    window_start=window_start,
                    window_end=window_end,
                    google_client=google_client,
                    oauth_client=oauth_client,
                )
                for extra_id in found_q:
                    if extra_id not in rec_new.verified_event_ids:
                        v_ok, _ = await _readback_verify_probe_event(
                            owner_id=cleaned_owner,
                            pinned_target=pinned_target,
                            event_id=extra_id,
                            probe_tag=rec_new.probe_tag,
                            expected_desc_marker=rec_new.expected_desc_marker,
                            google_client=google_client,
                            oauth_client=oauth_client,
                        )
                        if v_ok:
                            _record_verified_id(rec_new, extra_id)
                list_query_ok = ok_q and (not trunc_q) and (rec_new.event_id in found_q)
                checks.append(
                    _make_check(
                        "write_roundtrip_list_query",
                        "passed" if list_query_ok else "failed",
                        "官方 MCP list_events(fullText) 精确查回临时测试日程"
                        if list_query_ok
                        else "list_events(fullText) 未完整命中临时测试日程",
                    )
                )
            else:
                checks.append(
                    _make_check(
                        "write_roundtrip_list_query",
                        "failed",
                        "前置创建或读回核对未通过，跳过 fullText 查回",
                    )
                )

            # B2.3: Cross-channel read-back via RUNNING research bridge restricted gws env
            if create_ok and rec_new.event_id:
                readback_reason = ""
                try:
                    if bridge_get_event_fn is not None:
                        bridge_ev = await bridge_get_event_fn(event_id=rec_new.event_id)
                    else:
                        bridge_ev = await fetch_bridge_legacy_gws_event(
                            event_id=rec_new.event_id,
                            bridge_url=bridge_url,
                            admin_token=bridge_admin_token,
                            http_client=http_client,
                        )
                except Exception as exc:
                    bridge_ev = None
                    readback_reason = f"运行中研究桥 gws 读回异常：{type(exc).__name__}"

                if isinstance(bridge_ev, Mapping):
                    b_id = str(bridge_ev.get("id") or "").strip()
                    b_summary = str(bridge_ev.get("summary") or "")
                    b_desc = str(bridge_ev.get("description") or "")
                    bridge_readback_ok = (
                        b_id == rec_new.event_id
                        and rec_new.probe_tag in b_summary
                        and TRACKER_GCAL_MARKER in b_desc
                    )
                    readback_reason = (
                        "运行中研究桥（受限 gws 子进程环境）按同一 Event.id 精确读回测试日程且标题与标记一致"
                        if bridge_readback_ok
                        else "运行中研究桥读回内容与官方 MCP 创建结果不一致"
                    )
                elif not readback_reason:
                    readback_reason = "运行中研究桥 POST /internal/tracker-calendar/legacy-gws (get_event) 读回失败"
                checks.append(
                    _make_check(
                        "cross_channel_bridge_gws_readback",
                        "passed" if bridge_readback_ok else "failed",
                        readback_reason,
                    )
                )
            else:
                checks.append(
                    _make_check(
                        "cross_channel_bridge_gws_readback",
                        "failed",
                        "前置创建或读回核对未通过，跳过运行中研究桥跨通道读回",
                    )
                )

            # B2.4: Delete verified canonical-marker event(s) and confirm gone via read-back
            if rec_new.verified_event_ids or rec_new.create_uncertain:
                delete_new_ok, del_new_reason = await _verify_and_delete_all(rec_new)
                if not create_ok:
                    delete_new_ok = False
                checks.append(
                    _make_check(
                        "write_roundtrip_delete_new_marker",
                        "passed" if delete_new_ok else "failed",
                        f"新标记测试日程：{del_new_reason}",
                    )
                )
            else:
                checks.append(
                    _make_check(
                        "write_roundtrip_delete_new_marker",
                        "failed",
                        "未获得经读回核对的测试日程 ID，无法验证新标记删除",
                    )
                )

            # B2.5a & B2.5b: TWO SEPARATE legacy-marker test events ("Scanned " & "扫描日期：")
            # Created through the EXACT SAME pinned execute_tracker_calendar_official_mcp executor!
            async def _run_legacy_marker_case(
                rec: _ProbeEventRecord,
                *,
                check_name: str,
                description: str,
                start_hm: str,
                end_hm: str,
                desc_label: str,
            ) -> bool:
                rec.create_attempted = True
                try:
                    ins_payload, ins_cal = await execute_tracker_calendar_official_mcp(
                        owner_id=cleaned_owner,
                        operation="insert_event",
                        arguments={
                            "summary": f"Dalton Probe (PROBE) Earnings — {rec.probe_tag} [BMO]",
                            "description": description,
                            "start": {
                                "dateTime": f"{probe_day}T{start_hm}:00",
                                "timeZone": "America/New_York",
                            },
                            "end": {
                                "dateTime": f"{probe_day}T{end_hm}:00",
                                "timeZone": "America/New_York",
                            },
                        },
                        google_client=google_client,
                        oauth_client=oauth_client,
                        now_et=ref_now,
                        pinned_target=pinned_target,
                        preserve_legacy_description=True,
                    )
                except Exception as exc:
                    ins_payload = {"ok": False, "status": f"exception:{type(exc).__name__}"}
                    ins_cal = ""
                    rec.create_uncertain = True

                ins_status = str(ins_payload.get("status") or "")
                ins_data = ins_payload.get("data") if ins_payload.get("ok") is True else None
                raw_returned_id = (
                    str(ins_data.get("id") or "").strip()
                    if isinstance(ins_data, Mapping)
                    else ""
                )

                if ins_status == "elicitation_required":
                    rec.create_uncertain = True
                    checks.append(
                        _make_check(
                            check_name,
                            "failed",
                            f"创建历史标记（{desc_label}）测试日程触发交互确认拦截（请评估启动预案 A）",
                        )
                    )
                    return False
                if ins_status == "pinned_target_mismatch":
                    rec.create_uncertain = True
                    checks.append(
                        _make_check(
                            check_name,
                            "failed",
                            f"历史标记（{desc_label}）创建前固定目标已变更，执行器已拒绝写入",
                        )
                    )
                    return False

                # ALWAYS read back by ID on pinned target calendar before accepting the event ID!
                if raw_returned_id and (not ins_cal or ins_cal == rec.calendar_id):
                    rb_ok, rb_rsn = await _readback_verify_probe_event(
                        owner_id=cleaned_owner,
                        pinned_target=pinned_target,
                        event_id=raw_returned_id,
                        probe_tag=rec.probe_tag,
                        expected_desc_marker=rec.expected_desc_marker,
                        google_client=google_client,
                        oauth_client=oauth_client,
                    )
                    if rb_ok:
                        _record_verified_id(rec, raw_returned_id)
                    else:
                        rec.create_uncertain = True
                        checks.append(
                            _make_check(
                                check_name,
                                "failed",
                                f"历史标记（{desc_label}）创建返回 ID 经读回核对未通过（{rb_rsn}），已拒绝直接删除",
                            )
                        )
                        return False
                else:
                    rec.create_uncertain = True
                    checks.append(
                        _make_check(
                            check_name,
                            "failed",
                            f"创建历史标记（{desc_label}）测试日程失败或未返回有效事件 ID（status={ins_status}）",
                        )
                    )
                    return False

                del_ok, del_reason = await _verify_and_delete_all(rec)
                checks.append(
                    _make_check(
                        check_name,
                        "passed" if del_ok else "failed",
                        f"历史标记（{desc_label}）独立测试日程：{del_reason}",
                    )
                )
                return del_ok

            legacy_en_delete_ok = await _run_legacy_marker_case(
                rec_legacy_en,
                check_name="write_roundtrip_legacy_marker_en_delete",
                description=f"https://probe.local/{rec_legacy_en.probe_tag}\nScanned {ref_now.date().isoformat()}",
                start_hm="08:30",
                end_hm="09:00",
                desc_label="Scanned ",
            )
            legacy_zh_delete_ok = await _run_legacy_marker_case(
                rec_legacy_zh,
                check_name="write_roundtrip_legacy_marker_zh_delete",
                description=f"来源：IR\n扫描日期：{ref_now.date().isoformat()}",
                start_hm="09:00",
                end_hm="09:30",
                desc_label="扫描日期：",
            )
        finally:
            # Guaranteed fail-closed cleanup & recovery pass for EVERY attempted probe record
            uncleaned: list[dict[str, Any]] = []
            for rec in all_records:
                if not rec.create_attempted or rec.delete_confirmed_gone:
                    continue
                try:
                    ok_c, reason_c = await _verify_and_delete_all(rec)
                except Exception as exc:
                    ok_c = False
                    reason_c = f"cleanup_exception:{type(exc).__name__}"
                if not ok_c or not rec.delete_confirmed_gone:
                    uncleaned.append(
                        {
                            "label": rec.label,
                            "marker": rec.probe_tag,
                            "event_ids": (
                                list(rec.verified_event_ids)
                                if rec.verified_event_ids
                                else ["<unknown: search by marker>"]
                            ),
                            "event_id": rec.event_id or "<unknown: search by marker>",
                            "calendar_hint": rec.calendar_hint,
                            "status": rec.last_status or reason_c,
                            "recovery_action": (
                                f"在目标财报子日历（尾号 {rec.calendar_hint}）按完整标题标记 {rec.probe_tag} "
                                "核对并手工删除该测试日程"
                            ),
                        }
                    )

        cleanup_verified = len(uncleaned) == 0
        checks.append(
            _make_check(
                "write_roundtrip_cleanup_verified",
                "passed" if cleanup_verified else "failed",
                "全部临时测试日程已删除并经读回确认零残留"
                if cleanup_verified
                else f"存在 {len(uncleaned)} 条测试日程未确认清理干净，请按 recovery_info 排查",
                uncleaned_count=len(uncleaned),
            )
        )

        write_ok = (
            has_read
            and has_write
            and create_ok
            and list_query_ok
            and bridge_readback_ok
            and delete_new_ok
            and legacy_en_delete_ok
            and legacy_zh_delete_ok
            and cleanup_verified
            and all(c["ok"] for c in checks)
        )

        out_payload: dict[str, Any] = {
            "ok": write_ok,
            "command": "prod-write-roundtrip",
            "database_name": db_name,
            "owner_id": cleaned_owner,
            "calendar_hint": cal_hint,
            "bridge_gcal_backend": bridge_gcal_backend,
            "has_read_scope": has_read,
            "has_write_scope": has_write,
            "write_roundtrip": {
                "ok": write_ok,
                "create_ok": create_ok,
                "list_query_ok": list_query_ok,
                "bridge_readback_ok": bridge_readback_ok,
                "delete_new_ok": delete_new_ok,
                "legacy_en_delete_ok": legacy_en_delete_ok,
                "legacy_zh_delete_ok": legacy_zh_delete_ok,
                "cleanup_verified": cleanup_verified,
            },
            "checks": checks,
        }
        if uncleaned:
            out_payload["recovery_info"] = uncleaned
        return (0 if write_ok else 1), out_payload


# ---------------------------------------------------------------------------
# Switchover drain (drain)
# ---------------------------------------------------------------------------


async def run_drain(
    *,
    target: str,
    automation_ids: Sequence[str],
    wait_seconds: int = 600,
    poll_interval: float = 5.0,
    prepare_config_path: Path | None = None,
    state_root: Path | None = None,
    research_home: Path | None = None,
    bridge_env_file: Path | None = None,
    count_running_fn: Any = None,
    check_locks_fn: Any = None,
) -> tuple[int, dict[str, Any]]:
    """Poll until target automation executions (and mail prepare + image worker locks) drain, or exit 2 on timeout."""
    if target not in ("calendar", "mail"):
        return 1, {
            "ok": False,
            "command": "drain",
            "error": f"invalid target: {target}",
            "checks": [_make_check("drain_target", "failed", f"不支持的排空目标：{target}")],
        }

    ids = [str(aid).strip() for aid in automation_ids if str(aid).strip()]
    if not ids:
        return 1, {
            "ok": False,
            "command": "drain",
            "target": target,
            "error": "no target automation IDs configured",
            "checks": [
                _make_check("drain_automation_ids", "failed", "未配置目标自动化任务 ID")
            ],
        }

    db_name = _configured_pool_database_name()
    resolved_state_root: Path | None = None
    resolved_research_home: Path | None = None
    if target == "mail" and check_locks_fn is None:
        try:
            resolved_state_root = resolve_mail_prepare_state_root(
                prepare_config_path=prepare_config_path,
                state_root=state_root,
                bridge_env_file=bridge_env_file,
            )
            resolved_research_home = resolve_mail_research_home(
                research_home=research_home,
                bridge_env_file=bridge_env_file,
            )
        except MailLockCheckError as exc:
            return 1, {
                "ok": False,
                "command": "drain",
                "target": target,
                "database_name": db_name,
                "drained": False,
                "error": str(exc),
                "checks": [
                    _make_check("host_mail_locks_idle", "failed", f"宿主机锁配置不可读：{exc}")
                ],
            }

    counter = count_running_fn or _count_running_executions
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    sleep_s = max(0.05, float(poll_interval))
    running_count = 0
    active_locks: list[str] = []

    def _build_drain_checks(rc_count: int, locks: list[str]) -> list[dict[str, Any]]:
        out = [
            _make_check(
                "automation_executions_idle",
                "passed" if rc_count == 0 else "failed",
                "在途自动化执行已全部结案（pending/waiting/running 合计 0）"
                if rc_count == 0
                else f"排空超时，仍有 {rc_count} 条自动化执行未结案（pending/waiting/running）；"
                "保持自动化暂停，等其结案后重跑 drain（退出码 2）",
                running_count=rc_count,
            )
        ]
        if target == "mail":
            out.append(
                _make_check(
                    "host_mail_locks_idle",
                    "passed" if not locks else "failed",
                    "宿主机晨晚报准备锁与图片工作锁均已空闲"
                    if not locks
                    else f"排空超时，仍有活跃宿主机锁：{', '.join(locks)}",
                    active_locks=list(locks),
                )
            )
        return out

    async def _poll_loop() -> tuple[int, dict[str, Any]]:
        nonlocal running_count, active_locks
        while True:
            running_count = int(await counter(ids))
            if target == "mail":
                try:
                    if check_locks_fn is not None:
                        active_locks = list(check_locks_fn(resolved_state_root or research_home))
                    else:
                        assert resolved_state_root is not None
                        assert resolved_research_home is not None
                        active_locks = list(
                            check_mail_host_locks(
                                resolved_state_root,
                                research_home=resolved_research_home,
                                bridge_env_file=bridge_env_file,
                            )
                        )
                except MailLockCheckError as exc:
                    return 1, {
                        "ok": False,
                        "command": "drain",
                        "target": target,
                        "database_name": db_name,
                        "drained": False,
                        "error": str(exc),
                        "checks": [
                            _make_check(
                                "automation_executions_idle",
                                "passed" if running_count == 0 else "failed",
                                "在途自动化执行已全部结案（pending/waiting/running 合计 0）"
                                if running_count == 0
                                else f"当前仍有 {running_count} 条自动化执行运行中",
                                running_count=running_count,
                            ),
                            _make_check(
                                "host_mail_locks_idle",
                                "failed",
                                f"宿主机锁文件检查失败：{exc}",
                            ),
                        ],
                    }
            else:
                active_locks = []

            if running_count == 0 and not active_locks:
                return 0, {
                    "ok": True,
                    "command": "drain",
                    "target": target,
                    "database_name": db_name,
                    "drained": True,
                    "running_count": 0,
                    "active_locks": [],
                    "checks": _build_drain_checks(0, []),
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return DRAIN_TIMEOUT_EXIT_CODE, {
                    "ok": False,
                    "command": "drain",
                    "target": target,
                    "database_name": db_name,
                    "drained": False,
                    "running_count": running_count,
                    "active_locks": active_locks,
                    "checks": _build_drain_checks(running_count, active_locks),
                }
            await asyncio.sleep(min(sleep_s, remaining))

    if count_running_fn is None:
        async with open_probe_db_pool():
            return await _poll_loop()
    return await _poll_loop()


def _resolve_drain_automation_ids(target: str, explicit: Sequence[str] | None) -> list[str]:
    if explicit:
        return [s.strip() for s in explicit if s and s.strip()]
    if target == "calendar":
        val = os.getenv("DALTON_TRACKER_CALENDAR_AUTOMATION_ID", "").strip()
        return [val] if val else []
    ids: list[str] = []
    for key in (
        "DALTON_MARKET_DIGEST_AM_AUTOMATION_ID",
        "DALTON_MARKET_DIGEST_PM_AUTOMATION_ID",
    ):
        val = os.getenv(key, "").strip()
        if val:
            ids.append(val)
    return ids


async def run_mail_shadow_streak_check(
    *,
    required: int = 6,
    ingest_backend: str | None = None,
    as_of: datetime | None = None,
    holiday_dates: Sequence[str] = (),
    research_home: Path | None = None,
    bridge_env_file: Path | None = None,
    conn: Any = None,
) -> tuple[int, dict[str, Any]]:
    """Evaluate consecutive green shadow shifts using live DB cron schedules & execution outcomes."""
    from datetime import timedelta as _timedelta

    from src.dalton.database.market_digest import (
        load_market_digest_shift_schedules_and_outcomes,
    )

    eff_as_of = as_of if as_of is not None else datetime.now(UTC)
    if eff_as_of.tzinfo is None:
        eff_as_of = eff_as_of.replace(tzinfo=UTC)
    data_root = resolve_mail_research_home(
        research_home=research_home,
        bridge_env_file=bridge_env_file,
    )
    lookback_since = eff_as_of - _timedelta(days=max(28, int(required) * 5))

    async def _query() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return await load_market_digest_shift_schedules_and_outcomes(
            since=lookback_since,
            conn=conn,
        )

    if conn is None:
        async with open_probe_db_pool():
            schedules, outcomes = await _query()
    else:
        schedules, outcomes = await _query()

    runtime_scripts = str(
        (Path(__file__).resolve().parents[3] / "scripts" / "dalton" / "research_runtime" / "scripts").resolve()
    )
    if runtime_scripts not in sys.path:
        sys.path.insert(0, runtime_scripts)
    import feishu_mail_ingest as fmi

    if not schedules:
        return 1, {
            "ok": False,
            "error": "no_active_market_digest_schedules",
            "data_root": str(data_root),
            "as_of": eff_as_of.isoformat(),
            "consecutive_green": 0,
            "required": int(required),
            "rules_version": int(fmi.SHADOW_COMPARE_RULES_VERSION),
            "ready_for_cutover": False,
            "schedules": [],
            "shifts": [],
        }

    streak = fmi.count_consecutive_green_shadow_shifts(
        data_root,
        required=int(required),
        schedules=schedules,
        as_of=eff_as_of,
        holiday_dates=list(holiday_dates),
        execution_outcomes=outcomes,
        ingest_backend=(str(ingest_backend).strip() or None) if ingest_backend else None,
        min_rules_version=fmi.SHADOW_COMPARE_RULES_VERSION,
    )
    payload = {
        "ok": True,
        "data_root": str(data_root),
        "as_of": eff_as_of.isoformat(),
        "rules_version": int(fmi.SHADOW_COMPARE_RULES_VERSION),
        "schedules": schedules,
        **streak,
    }
    return (0 if streak.get("ready_for_cutover") else 2), payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Google Workspace official MCP migration probe, drill & drain CLI (Everflow ops).",
        # The --env-file pre-scan only knows full option names; abbreviations must not slip past it.
        allow_abbrev=False,
    )
    parser.add_argument(
        "--env-file",
        default="",
        help="Optional deployment .env file to load before reading defaults (process env & CLI flags take precedence).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("prod-readonly-check", "calendar"):
        p_prod = sub.add_parser(
            name,
            help="Probe ① Stage B1 (ALWAYS read-only): verify production tracker account/calendar against running bridge, UTC-bounded EST/EDT window, MCP timezone, strict response schema & pagination.",
        )
        p_prod.add_argument(
            "--owner-id", default=os.getenv("DALTON_TRACKER_CALENDAR_OWNER_ID", "")
        )
        p_prod.add_argument("--calendar-id", default="")
        p_prod.add_argument("--bridge-url", default="")
        p_prod.add_argument(
            "--require-write",
            action="store_true",
            help="Fail non-zero if owner has not explicitly granted write permission (still strictly read-only).",
        )
        p_prod.add_argument(
            "--check-legacy-health",
            action="store_true",
            help="Also verify rollback channel POST /internal/tracker-calendar/legacy-gws health_check.",
        )
        p_prod.add_argument(
            "--legacy-only",
            action="store_true",
            help="Standalone read-only rollback self-check for legacy_gws only (independent of official MCP availability).",
        )

    p_write = sub.add_parser(
        "prod-write-roundtrip",
        help="Probe ① Stage B2 (EXPLICIT write probe): scoped [PROBE-<uuid>] create, get_event read-back verify, fullText query, running-bridge cross-channel read-back, canonical & dual legacy-marker delete + read-back confirmation.",
    )
    p_write.add_argument(
        "--owner-id", default=os.getenv("DALTON_TRACKER_CALENDAR_OWNER_ID", "")
    )
    p_write.add_argument("--calendar-id", default="")
    p_write.add_argument("--bridge-url", default="")

    p_drain = sub.add_parser(
        "drain",
        help="Poll until target automation executions (pending/waiting/running) and host locks finish (exits 2 on timeout).",
    )
    p_drain.add_argument("--target", choices=("calendar", "mail"), required=True)
    p_drain.add_argument("--wait-seconds", type=int, default=600)
    p_drain.add_argument("--poll-interval", type=float, default=5.0)
    p_drain.add_argument("--automation-id", action="append", default=[])
    p_drain.add_argument("--prepare-config", default="")
    p_drain.add_argument("--state-root", default="")
    p_drain.add_argument("--research-home", default="")
    p_drain.add_argument(
        "--bridge-env-file", default=os.getenv("DALTON_BRIDGE_ENV_FILE", "")
    )

    p_streak = sub.add_parser(
        "mail-shadow-streak",
        help="Account consecutive green market-digest shadow shifts against live cron schedules and execution terminal states (exits 0 when ready, 2 when not yet ready).",
    )
    p_streak.add_argument("--required", type=int, default=6)
    p_streak.add_argument("--backend", default="")
    p_streak.add_argument("--as-of", default="", help="Optional ISO-8601 timestamp (defaults to now UTC).")
    p_streak.add_argument("--holiday", action="append", default=[], help="Off-day date YYYY-MM-DD (repeatable).")
    p_streak.add_argument("--research-home", default="")
    p_streak.add_argument(
        "--bridge-env-file", default=os.getenv("DALTON_BRIDGE_ENV_FILE", "")
    )

    return parser


def _extract_cli_env_file(argv: Sequence[str] | None) -> Path | None:
    tokens = list(sys.argv[1:] if argv is None else argv)
    found: Path | None = None
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            break
        if tok == "--env-file":
            if idx + 1 >= len(tokens):
                raise DeploymentEnvFileError("explicit --env-file requires a path")
            val = tokens[idx + 1].strip()
            if not val or val == "--":
                raise DeploymentEnvFileError("explicit --env-file path is empty")
            found = Path(val).expanduser()
            idx += 2
            continue
        if tok.startswith("--env-file="):
            val = tok.split("=", 1)[1].strip()
            if not val:
                raise DeploymentEnvFileError("explicit --env-file path is empty")
            found = Path(val).expanduser()
            idx += 1
            continue
        idx += 1
    return found


def main(argv: Sequence[str] | None = None) -> int:
    # Load shared deployment .env BEFORE parsing defaults so DALTON_TRACKER_CALENDAR_OWNER_ID,
    # DALTON_TRACKER_CALENDAR_AUTOMATION_ID, DB_*, etc. are populated without overriding
    # already-exported shell env vars or explicit CLI flags.
    try:
        load_deployment_env(env_file=_extract_cli_env_file(argv))
    except DeploymentEnvFileError as exc:
        err_msg = str(exc)
        print(err_msg, file=sys.stderr)
        print(
            json.dumps(
                {
                    "ok": False,
                    "error_code": "env_file_load_failed",
                    "error": err_msg,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command in ("prod-readonly-check", "calendar"):
        code, payload = asyncio.run(
            run_prod_readonly_check(
                owner_id=args.owner_id,
                expected_calendar_id=args.calendar_id or None,
                bridge_url=args.bridge_url or None,
                require_write=bool(args.require_write),
                check_legacy_health=bool(args.check_legacy_health),
                legacy_only=bool(args.legacy_only),
            )
        )
    elif args.command == "prod-write-roundtrip":
        code, payload = asyncio.run(
            run_prod_write_roundtrip(
                owner_id=args.owner_id,
                expected_calendar_id=args.calendar_id or None,
                bridge_url=args.bridge_url or None,
            )
        )
    elif args.command == "drain":
        ids = _resolve_drain_automation_ids(args.target, args.automation_id)
        prep_cfg = Path(args.prepare_config).expanduser() if args.prepare_config else None
        sr = Path(args.state_root).expanduser() if args.state_root else None
        home = Path(args.research_home).expanduser() if args.research_home else None
        benv = Path(args.bridge_env_file).expanduser() if args.bridge_env_file else None
        code, payload = asyncio.run(
            run_drain(
                target=args.target,
                automation_ids=ids,
                wait_seconds=args.wait_seconds,
                poll_interval=args.poll_interval,
                prepare_config_path=prep_cfg,
                state_root=sr,
                research_home=home,
                bridge_env_file=benv,
            )
        )
    elif args.command == "mail-shadow-streak":
        home = Path(args.research_home).expanduser() if args.research_home else None
        benv = Path(args.bridge_env_file).expanduser() if args.bridge_env_file else None
        as_of_dt: datetime | None = None
        if str(args.as_of or "").strip():
            as_of_dt = datetime.fromisoformat(str(args.as_of).strip().replace("Z", "+00:00"))
        code, payload = asyncio.run(
            run_mail_shadow_streak_check(
                required=int(args.required),
                ingest_backend=str(args.backend or "").strip() or None,
                as_of=as_of_dt,
                holiday_dates=list(args.holiday or []),
                research_home=home,
                bridge_env_file=benv,
            )
        )
    else:
        code, payload = 1, {"ok": False, "error": f"unknown command: {args.command}"}

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
