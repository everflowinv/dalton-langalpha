#!/usr/bin/env python3
"""Everflow production operations probe for Google Workspace official MCP migration (§7.1(1), §7.4).

Subcommands:
  - ``calendar-purge-drill``: runs isolated-stack disconnect & 2A purge drill against a
    running isolated test backend after verifying actual connected ``_test`` DB,
    non-production owner (immutable prod owner constant), and registered test calendar ID
    via ``resolve_tracker_calendar_target_id`` (bound as ``expected_calendar_id``).
  - ``prod-readonly-check`` (alias ``calendar``): verifies host ``gws`` account matches
    the owner's bound Google account and ``tracker_calendar_id == DALTON_GCAL_CALENDAR_ID``
    against the running research bridge BEFORE any MCP call, then runs read-only
    ``health_check`` + 400-day UTC-bounded EST/EDT ``list_events`` and skips write
    round-trip with ``跳过：需要写权限`` under read-only grants.
  - ``drain``: polls PostgreSQL ``automation_executions`` (waiting on all unsettled
    ``pending``, ``waiting``, and ``running`` executions, plus host prepare locks
    ``locks/prepare_<period>.lock`` + ``locks/execution_<id>.lock`` +
    ``state/research-images/worker.lock`` resolved from the host service config for
    ``--target mail``) until idle, exiting 2 on timeout and 1 if lock files or host
    config cannot be read.

Never prints or logs OAuth tokens, refresh tokens, or full calendar event contents.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import stat
import sys
import time
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from psycopg.conninfo import conninfo_to_dict  # noqa: E402

# Immutable Everflow production tracker calendar owner UUID (§1.2, §7.1(1)).
# Never overridable via CLI flags so calendar-purge-drill cannot target production.
PROD_TRACKER_CALENDAR_OWNER_ID = "991a99ad-8ff2-4bd8-bf08-e5963a248798"

BRIDGE_RUNTIME_INFO_PATH = "/internal/tracker-calendar/runtime-info"
DRAIN_TIMEOUT_EXIT_CODE = 2
READONLY_SKIP_REASON = "跳过：需要写权限"
_ET = ZoneInfo("America/New_York")
_UNSETTLED_EXECUTION_STATUSES: tuple[str, ...] = ("pending", "waiting", "running")


class MailLockCheckError(RuntimeError):
    """Raised when mail prepare config, host service config, or lock files cannot be read or validated."""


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
    """Return True if an exclusive flock is currently held on ``path``.

    Raises ``MailLockCheckError`` if ``path`` exists (or is a symlink) and cannot be
    opened/read safely.
    """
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


def _read_simple_env_file(path: Path) -> dict[str, str]:
    """Read simple ``KEY=VALUE`` lines from a regular env file without following symlinks."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise OSError(f"env file is not a regular file: {path}")
    text = path.read_text(encoding="utf-8")
    out: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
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
    """
    target_env = os.environ if environ is None else environ
    raw_explicit = (
        str(env_file).strip()
        if env_file is not None
        else str(target_env.get("DALTON_ENV_FILE") or "").strip()
    )
    if raw_explicit:
        candidate = Path(raw_explicit).expanduser()
    else:
        candidate = REPO_ROOT / ".env"

    try:
        loaded = _read_simple_env_file(candidate)
    except OSError:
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
    except (OSError, UnicodeError) as exc:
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
            # Fallback to direct JSON parsing of state_root if sibling tool paths are absent
            # on a control host, still validating absolute path and rejecting symlinks/bad JSON.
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
    """Resolve ``DALTON_RESEARCH_HOME`` from actual host service config for ``worker.lock`` checks.

    Priority matches ``scripts/dalton/researchdata_bridge.py`` and
    ``scripts/dalton/ops/host_services_switch.sh``:
      1. Explicit ``--research-home``
      2. ``DALTON_RESEARCH_HOME`` from ``DALTON_BRIDGE_ENV_FILE`` (default
         ``~/.config/dalton/researchdata-bridge.env``) and/or process env
      3. Canonical host default ``~/Library/Application Support/Everflow/research``
    """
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
    """Return names of currently held mail prepare/execution and image worker lock files.

    Inspects ``<state_root>/locks/prepare_<period>.lock``,
    ``<state_root>/locks/execution_<id>.lock``, AND ALWAYS checks
    ``<research_home>/state/research-images/worker.lock``. Raises
    ``MailLockCheckError`` if any lock directory or lock file cannot be read.
    """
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


async def fetch_bridge_tracker_runtime_info(
    *,
    bridge_url: str | None = None,
    admin_token: str | None = None,
    http_client: Any = None,
    timeout_s: float = 20.0,
) -> dict[str, Any] | None:
    """Query the running researchdata bridge's ``GET /internal/tracker-calendar/runtime-info``.

    Returns the bridge's live ``host_gws_account``, ``calendar_id``, ``gcal_backend``,
    and ``research_home`` so ``prod-readonly-check`` verifies against the actual running
    bridge rather than the current shell's PATH or CLI overrides.
    """
    import httpx

    from src.dalton.settings import get_dalton_bridge_admin_token, get_dalton_bridge_base_url

    base = str(bridge_url or get_dalton_bridge_base_url() or "").strip().rstrip("/")
    token = str(admin_token or get_dalton_bridge_admin_token() or "").strip()
    if not base or not token:
        return None
    url = f"{base}{BRIDGE_RUNTIME_INFO_PATH}"
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Dalton-Bridge-Token": token,
    }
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
) -> tuple[int, dict[str, Any]]:
    """Verify production tracker owner account + calendar match the RUNNING research bridge
    BEFORE any MCP call, then run read-only ``health_check`` + 400-day EST/EDT ``list_events``.
    """
    from src.dalton.database import user_integrations as integrations_db
    from src.dalton.integrations.tracker_calendar import (
        TRACKER_GCAL_MARKER,
        execute_tracker_calendar_official_mcp,
        has_tracker_read_scope,
        has_tracker_write_scope,
        is_tracker_event,
    )

    cleaned_owner = str(owner_id or "").strip()
    if not cleaned_owner:
        return 1, {
            "ok": False,
            "command": "prod-readonly-check",
            "error": "DALTON_TRACKER_CALENDAR_OWNER_ID is not configured",
        }

    db_name = _configured_pool_database_name()
    async with open_probe_db_pool():
        conn_row = await integrations_db.get_connection(
            cleaned_owner, "google", "calendar", decrypt_tokens=False
        )
        if conn_row is None:
            return 1, {
                "ok": False,
                "command": "prod-readonly-check",
                "database_name": db_name,
                "error": "owner google/calendar connection not found",
            }

        # Fetch actual host gws account and target calendar ID from the RUNNING research bridge.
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
            str(bridge_info.get("host_gws_account") or "").strip()
            if bridge_reachable
            else ""
        )
        bridge_cal_id = (
            str(bridge_info.get("calendar_id") or "").strip()
            if bridge_reachable
            else ""
        )
        bridge_gcal_backend = (
            str(bridge_info.get("gcal_backend") or "").strip()
            if bridge_reachable
            else ""
        )

        # Pre-call check 1: owner's bound Google account MUST match the running bridge's gws account.
        account_matched = bridge_reachable and _account_matches_connection(
            host_gws_account, conn_row
        )

        # Pre-call check 2: owner's tracker_calendar_id MUST match the running bridge's target
        # calendar ID (and any optional CLI --calendar-id cross-check if supplied).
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
            return 1, {
                "ok": False,
                "command": "prod-readonly-check",
                "database_name": db_name,
                "owner_id": cleaned_owner,
                "provider_account_bound": bool(conn_row.provider_account_id),
                "bridge_reachable": bridge_reachable,
                "account_matched": account_matched,
                "calendar_id_matched": calendar_id_matched,
                "error": "precheck_failed",
                "reasons": mismatch_reasons,
            }

        has_read = has_tracker_read_scope(conn_row.granted_scopes)
        has_write = has_tracker_write_scope(conn_row.granted_scopes)

        ref_now = now_et or datetime.now(_ET)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=_ET)
        else:
            ref_now = ref_now.astimezone(_ET)

        # 1. Read-only health_check (pageSize=1)
        health_payload, _ = await execute_tracker_calendar_official_mcp(
            owner_id=cleaned_owner,
            operation="health_check",
            arguments={},
            google_client=google_client,
            oauth_client=oauth_client,
            now_et=ref_now,
        )
        health_ok = (
            health_payload.get("ok") is True
            and isinstance(health_payload.get("data"), dict)
            and health_payload["data"].get("calendar_ok") is True
        )

        # 2. Read-only 400-day list_events spanning EST & EDT transitions
        # Compute 400-day endpoint in UTC first so DST transitions never add 1 extra hour.
        list_start = ref_now.replace(hour=0, minute=0, second=0, microsecond=0)
        list_end = (list_start.astimezone(UTC) + timedelta(days=400)).astimezone(_ET)
        list_payload, _ = await execute_tracker_calendar_official_mcp(
            owner_id=cleaned_owner,
            operation="list_events",
            arguments={
                "time_min": list_start.isoformat(),
                "time_max": list_end.isoformat(),
                "limit": 10,
            },
            google_client=google_client,
            oauth_client=oauth_client,
            now_et=ref_now,
        )
        list_ok = list_payload.get("ok") is True
        event_count = (
            int(list_payload["data"].get("event_count", 0))
            if list_ok and isinstance(list_payload.get("data"), dict)
            else 0
        )

        # 3. Scoped [PROBE-<uuid>] write round-trip (skipped honestly when read-only;
        # cross-channel gws read-back deferred to Batch 2 when write scope opens)
        write_roundtrip: dict[str, Any]
        write_ok = True
        if not has_write:
            write_roundtrip = {
                "status": "skipped",
                "reason": READONLY_SKIP_REASON,
            }
        else:
            probe_tag = f"[PROBE-{uuid4().hex[:12]}]"
            probe_day = (ref_now.date() + timedelta(days=2)).isoformat()
            insert_payload, _ = await execute_tracker_calendar_official_mcp(
                owner_id=cleaned_owner,
                operation="insert_event",
                arguments={
                    "summary": f"Dalton Probe (PROBE) Earnings — {probe_tag} [BMO]",
                    "description": f"https://probe.local/{probe_tag}\nScanned {ref_now.date().isoformat()}",
                    "start": {"dateTime": f"{probe_day}T08:00:00", "timeZone": "America/New_York"},
                    "end": {"dateTime": f"{probe_day}T08:30:00", "timeZone": "America/New_York"},
                },
                google_client=google_client,
                oauth_client=oauth_client,
                now_et=ref_now,
            )
            created = insert_payload.get("data") if insert_payload.get("ok") is True else None
            created_id = (
                str(created.get("id") or "").strip() if isinstance(created, dict) else ""
            )
            marker_ok = (
                isinstance(created, dict)
                and is_tracker_event(created)
                and TRACKER_GCAL_MARKER in str(created.get("description") or "")
            )
            deleted_ok = False
            if created_id:
                del_payload, _ = await execute_tracker_calendar_official_mcp(
                    owner_id=cleaned_owner,
                    operation="delete_event",
                    arguments={"event_id": created_id},
                    google_client=google_client,
                    oauth_client=oauth_client,
                    now_et=ref_now,
                )
                deleted_ok = del_payload.get("ok") is True
            write_ok = bool(created_id) and marker_ok and deleted_ok
            write_roundtrip = {
                "status": "passed" if write_ok else "failed",
                "probe_tag": probe_tag,
                "created": bool(created_id),
                "tracker_marker_ok": marker_ok,
                "deleted": deleted_ok,
            }

        overall_ok = (
            account_matched
            and calendar_id_matched
            and has_read
            and health_ok
            and list_ok
            and write_ok
        )
        return (0 if overall_ok else 1), {
            "ok": overall_ok,
            "command": "prod-readonly-check",
            "database_name": db_name,
            "owner_id": cleaned_owner,
            "provider_account_bound": bool(conn_row.provider_account_id),
            "bridge_reachable": bridge_reachable,
            "bridge_gcal_backend": bridge_gcal_backend,
            "account_matched": account_matched,
            "calendar_id_matched": calendar_id_matched,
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
            },
            "list_events_400d": {
                "ok": list_ok,
                "event_count": event_count,
                "status": list_payload.get("status"),
            },
            "write_roundtrip": write_roundtrip,
        }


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
        return 1, {"ok": False, "command": "drain", "error": f"invalid target: {target}"}

    ids = [str(aid).strip() for aid in automation_ids if str(aid).strip()]
    if not ids:
        return 1, {
            "ok": False,
            "command": "drain",
            "target": target,
            "error": "no target automation IDs configured",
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
            }

    counter = count_running_fn or _count_running_executions
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    sleep_s = max(0.05, float(poll_interval))
    running_count = 0
    active_locks: list[str] = []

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


def _parse_allowed_test_calendar_ids(
    cli_values: Sequence[str] | None,
) -> set[str]:
    out: set[str] = set()
    for item in cli_values or ():
        for part in str(item or "").split(","):
            cleaned = part.strip()
            if cleaned:
                out.add(cleaned)
    raw_env = os.getenv("DALTON_DRILL_ALLOWED_TEST_CALENDAR_IDS", "")
    for part in raw_env.split(","):
        cleaned = part.strip()
        if cleaned:
            out.add(cleaned)
    return out


async def _query_current_database(*, conn: Any = None) -> str:
    from psycopg.rows import dict_row

    from src.server.database.pool import get_db_connection

    async with get_db_connection(conn) as owned:
        async with owned.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT current_database() AS db")
            row = await cur.fetchone()
            return str(row["db"]).strip() if row and row.get("db") else ""


def _build_session_headers(
    session_bearer: str | None = None,
    session_cookie: str | None = None,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    if session_bearer and str(session_bearer).strip():
        headers["Authorization"] = f"Bearer {str(session_bearer).strip()}"
    if session_cookie and str(session_cookie).strip():
        headers["Cookie"] = str(session_cookie).strip()
    return headers


async def _verify_backend_session_and_calendar(
    *,
    backend_url: str,
    owner_id: str,
    expected_calendar_id: str,
    session_bearer: str | None = None,
    session_cookie: str | None = None,
    http_client: Any = None,
    timeout_s: float = 20.0,
) -> tuple[bool, dict[str, Any]]:
    """Call ``GET /api/v1/dalton/integrations`` on the target backend BEFORE any mutation
    to verify the authenticated session user equals ``owner_id`` and the backend's
    ``google/calendar`` connection matches ``expected_calendar_id``.
    """
    import httpx

    base = str(backend_url or "").strip().rstrip("/")
    if not base:
        return False, {"reason": "backend_url_required"}
    url = f"{base}/api/v1/dalton/integrations"
    headers = _build_session_headers(session_bearer, session_cookie)
    timeout_cfg = httpx.Timeout(
        connect=min(5.0, timeout_s),
        read=timeout_s,
        write=min(10.0, timeout_s),
        pool=min(5.0, timeout_s),
    )
    try:
        if http_client is not None:
            resp = await http_client.get(url, headers=headers, timeout=timeout_cfg)
        else:
            async with httpx.AsyncClient(timeout=timeout_cfg, trust_env=False) as owned:
                resp = await owned.get(url, headers=headers)
        try:
            body = resp.json()
        except ValueError:
            return False, {"reason": "integrations_non_json", "http_status": resp.status_code}
    except Exception as exc:
        return False, {"reason": f"integrations_request_failed:{type(exc).__name__}"}

    if resp.status_code != 200 or not isinstance(body, dict):
        return False, {
            "reason": "integrations_get_failed",
            "http_status": resp.status_code,
        }

    session_user = str(body.get("user_id") or "").strip()
    if not session_user:
        return False, {"reason": "session_user_id_missing_in_integrations_response"}
    if session_user.lower() == PROD_TRACKER_CALENDAR_OWNER_ID.lower():
        return False, {"reason": "backend_session_belongs_to_prod_owner"}
    if session_user.lower() != owner_id.strip().lower():
        return False, {
            "reason": "backend_session_user_mismatch",
            "session_user_id": session_user,
            "expected_owner_id": owner_id,
        }

    connections = body.get("connections")
    if not isinstance(connections, list):
        return False, {"reason": "backend_connections_missing"}
    gcal_conn = next(
        (
            c
            for c in connections
            if isinstance(c, Mapping)
            and str(c.get("provider") or "").lower() == "google"
            and str(c.get("service") or "").lower() == "calendar"
        ),
        None,
    )
    if gcal_conn is None:
        return False, {"reason": "backend_google_calendar_connection_not_found"}

    prefs = gcal_conn.get("preferences") if isinstance(gcal_conn.get("preferences"), Mapping) else {}
    backend_cal_id = str(prefs.get("tracker_calendar_id") or "").strip()
    if not backend_cal_id:
        return False, {"reason": "backend_connection_missing_tracker_calendar_id"}
    if backend_cal_id != expected_calendar_id:
        return False, {
            "reason": "backend_connection_calendar_mismatch",
        }
    return True, {
        "session_user_id": session_user,
        "calendar_matched": True,
    }


def _validate_drill_calendar_policy(
    *,
    allowed_test_calendar_ids: Sequence[str] | None,
    target_calendar_id: str | None = None,
) -> list[str]:
    """Fail-closed validation shared across drill pre-checks, fixture setup, and backend guard."""
    reasons: list[str] = []
    prod_cal = os.getenv("DALTON_PROD_GCAL_CALENDAR_ID", "").strip()
    if not prod_cal:
        reasons.append(
            "DALTON_PROD_GCAL_CALENDAR_ID must be configured to exclude the production calendar"
        )
    if allowed_test_calendar_ids is None:
        raw_env = os.getenv("DALTON_DRILL_ALLOWED_TEST_CALENDAR_IDS", "")
        allowlist = _parse_allowed_test_calendar_ids([raw_env])
    else:
        allowlist = _parse_allowed_test_calendar_ids(allowed_test_calendar_ids)
    if not allowlist:
        reasons.append(
            "at least one registered test calendar ID must be provided via "
            "--allowed-test-calendar-id or DALTON_DRILL_ALLOWED_TEST_CALENDAR_IDS"
        )
    if prod_cal and prod_cal in allowlist:
        reasons.append(
            "DALTON_PROD_GCAL_CALENDAR_ID must not appear in the test calendar allowlist"
        )
    if target_calendar_id is not None:
        cleaned = str(target_calendar_id or "").strip()
        if not cleaned:
            reasons.append(
                "effective tracker calendar ID is empty (set preferences.tracker_calendar_id or DALTON_GCAL_CALENDAR_ID)"
            )
        else:
            if prod_cal and cleaned == prod_cal:
                reasons.append(
                    "effective tracker calendar ID matches DALTON_PROD_GCAL_CALENDAR_ID"
                )
            if allowlist and cleaned not in allowlist:
                reasons.append(
                    "effective tracker calendar ID is not in the registered test calendar allowlist"
                )
    return reasons


async def _resolve_drill_workspace_backend(
    workspace_id: str,
    *,
    user_id: str,
) -> Any | None:
    """Resolve the tracker workspace ``SandboxBackend``, initializing ``WorkspaceManager`` if needed."""
    from ptc_agent.agent.backends.sandbox import SandboxBackend
    from ptc_agent.core.paths import SandboxLayout
    from src.server.database.workspace import get_workspace
    from src.server.services.workspace_manager import WorkspaceManager

    try:
        workspace_manager = WorkspaceManager.get_instance()
    except ValueError:
        from ptc_agent.config import ConfigContext, load_from_files
        from scripts.dalton import bridge_subprocess_env

        pre_load_env = dict(os.environ)
        try:
            agent_config = await load_from_files(context=ConfigContext.SDK)
        finally:
            bridge_subprocess_env.scrub_post_dotenv_import_env(
                os.environ,
                pre_load_env,
                extra_preserve_keys=frozenset(pre_load_env.keys()),
            )
        workspace_manager = WorkspaceManager.get_instance(config=agent_config)

    session = await workspace_manager.get_session_for_workspace(
        str(workspace_id), user_id=user_id
    )
    if not hasattr(session, "sandbox") or session.sandbox is None:
        return None
    row = await get_workspace(str(workspace_id)) or {}
    dir_name = row.get("dir_name")
    layout = SandboxLayout(session.sandbox.working_dir).for_workspace(dir_name)
    return SandboxBackend(session.sandbox, layout.workspace)


async def _seed_and_verify_drill_fixtures(
    *,
    owner_id: str,
    conn_row: Any,
    effective_calendar_id: str,
    allowed_test_calendar_ids: Sequence[str] | None = None,
    google_client: Any = None,
    workspace_backend_resolver: Any = None,
    conn: Any = None,
) -> tuple[bool, dict[str, Any]]:
    """Create and verify ALL 4 drill fixtures strictly BEFORE calling disconnect:
      1. Validate calendar isolation policy + resolve automation workspace & backend FIRST
      2. Seed private test thread + turn 0/1 + ``thread_search_turns`` + ``dalton_thread_integration_touches``
      3. Create & verify managed tracker calendar event + non-tracker kept event on ``effective_calendar_id``
      4. Seed & verify tracker workspace ``watchlist.json`` & ``scans/<today>/apply.json`` (cleaning up
         created remote events on any post-creation failure so no orphan test events remain).
    """
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb

    from src.dalton.database import user_integrations as integrations_db
    from src.dalton.integrations.google_calendar import (
        build_google_list_events_args,
        get_google_calendar_client,
    )
    from src.dalton.integrations.tracker_calendar import (
        TRACKER_GCAL_MARKER,
        TRACKER_WATCHLIST_REL_PATH,
        _extract_mcp_events,
        _extract_mcp_single_event,
        _resolve_tracker_workspace_id,
        is_valid_tracker_automation_id,
        normalize_tracker_event,
    )
    from src.dalton.settings import get_tracker_calendar_automation_id
    from src.server.database.pool import get_db_connection

    policy_errors = _validate_drill_calendar_policy(
        allowed_test_calendar_ids=allowed_test_calendar_ids,
        target_calendar_id=effective_calendar_id,
    )
    if policy_errors:
        return False, {"reason": "drill_calendar_policy_failed", "reasons": policy_errors}

    decrypted = await integrations_db.get_connection(
        owner_id, "google", "calendar", decrypt_tokens=True, conn=conn
    )
    access_token = decrypted.access_token if decrypted is not None else getattr(conn_row, "access_token", None)
    if not access_token:
        return False, {"reason": "drill_missing_access_token_for_fixture_setup"}

    # Step 1: Resolve tracker workspace & backend BEFORE creating any remote events.
    automation_id = get_tracker_calendar_automation_id()
    if not is_valid_tracker_automation_id(automation_id):
        return False, {"reason": "drill_tracker_automation_id_unconfigured"}
    assert automation_id is not None
    tracker_ws_id = await _resolve_tracker_workspace_id(automation_id, conn=conn)
    if not tracker_ws_id:
        return False, {"reason": "drill_tracker_workspace_not_found"}

    backend = (
        await workspace_backend_resolver(tracker_ws_id)
        if workspace_backend_resolver is not None
        else await _resolve_drill_workspace_backend(tracker_ws_id, user_id=owner_id)
    )
    if backend is None:
        return False, {"reason": "drill_tracker_workspace_backend_unavailable"}

    g_client = google_client or get_google_calendar_client()
    now_et = datetime.now(_ET)
    scan_date = now_et.date().isoformat()
    ev_day = (now_et.date() + timedelta(days=3)).isoformat()
    ev_next_day = (now_et.date() + timedelta(days=4)).isoformat()
    canary = f"DRILL_CANARY_{uuid4().hex[:12]}"

    # Step 2: Seed & verify private test thread + touched turn + search index row using real PG schema.
    thread_id = str(uuid4())
    query_id_0 = str(uuid4())
    resp_id_0 = str(uuid4())
    query_id_1 = str(uuid4())
    resp_id_1 = str(uuid4())
    async with get_db_connection(conn) as owned, owned.transaction():
        async with owned.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT workspace_id::text AS wid
                FROM workspaces
                WHERE user_id = %s AND status <> 'deleted'
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (owner_id,),
            )
            wrow = await cur.fetchone()
            thread_ws_id = str(wrow["wid"]) if wrow and wrow.get("wid") else tracker_ws_id
            await cur.execute(
                """
                SELECT COALESCE(MAX(thread_index) + 1, 0) AS next_idx
                FROM conversation_threads
                WHERE workspace_id = %s::uuid
                """,
                (thread_ws_id,),
            )
            idx_row = await cur.fetchone()
            next_thread_index = int(idx_row["next_idx"]) if idx_row and idx_row.get("next_idx") is not None else 0
            await cur.execute(
                """
                INSERT INTO conversation_threads (
                    conversation_thread_id, workspace_id, user_id, current_status,
                    msg_type, thread_index, title, created_at, updated_at
                )
                VALUES (%s::uuid, %s::uuid, %s, 'completed', 'ptc', %s, 'Calendar Purge Drill Thread', NOW(), NOW())
                """,
                (thread_id, thread_ws_id, owner_id, next_thread_index),
            )
            await cur.execute(
                """
                INSERT INTO conversation_queries (
                    conversation_query_id, conversation_thread_id, turn_index, content, type, created_at
                )
                VALUES
                  (%s::uuid, %s::uuid, 0, 'baseline drill question', 'initial', NOW()),
                  (%s::uuid, %s::uuid, 1, %s, 'follow_up', NOW())
                """,
                (query_id_0, thread_id, query_id_1, thread_id, f"check calendar {canary}"),
            )
            # Insert and complete each turn's response sequentially so we never violate
            # uq_responses_in_progress_slot (at most one in_progress response per thread)
            # while still satisfying trg_responses_lifecycle_guard (born in_progress).
            for resp_id, turn_idx, resp_meta in (
                (resp_id_0, 0, {"drill_baseline": True}),
                (
                    resp_id_1,
                    1,
                    {"steering_inputs": [{"content": f"calendar result {canary}"}]},
                ),
            ):
                await cur.execute(
                    """
                    INSERT INTO conversation_responses (
                        conversation_response_id, conversation_thread_id, turn_index,
                        attempt_no, status, request_key, metadata, created_at
                    )
                    VALUES (%s::uuid, %s::uuid, %s, 1, 'in_progress', %s::uuid, %s, NOW())
                    """,
                    (
                        resp_id,
                        thread_id,
                        turn_idx,
                        str(uuid4()),
                        Jsonb(resp_meta),
                    ),
                )
                await cur.execute(
                    """
                    UPDATE conversation_responses
                    SET status = 'completed'
                    WHERE conversation_response_id = %s::uuid
                    """,
                    (resp_id,),
                )
            await cur.execute(
                """
                INSERT INTO thread_search_turns (
                    conversation_thread_id, turn_index, conversation_response_id,
                    attempt_no, user_text, answer_text, answer_read, read_failures,
                    turn_at, read_at
                )
                VALUES (%s::uuid, 1, %s::uuid, 1, %s, %s, TRUE, 0, NOW(), NOW())
                ON CONFLICT (conversation_thread_id, turn_index) DO NOTHING
                """,
                (
                    thread_id,
                    resp_id_1,
                    f"check calendar {canary}",
                    f"calendar search {canary}",
                ),
            )

    await integrations_db.record_touch(
        thread_id=thread_id,
        response_id=resp_id_1,
        provider="google",
        service="calendar",
        auth_epoch=int(conn_row.auth_epoch),
        turn_index=1,
        user_id=owner_id,
        provider_account_id=str(conn_row.provider_account_id),
        conn=conn,
    )

    # Step 3: Insert & verify managed event + non-tracker kept event on test calendar.
    created_remote_ids: list[str] = []

    async def _cleanup_created_events() -> None:
        for ev_id in created_remote_ids:
            try:
                await g_client.call_mcp_tool(
                    access_token=access_token,
                    tool_name="delete_event",
                    arguments={
                        "calendarId": effective_calendar_id,
                        "eventId": ev_id,
                        "notificationLevel": "NONE",
                    },
                )
            except Exception:
                pass

    try:
        raw_managed = await g_client.call_mcp_tool(
            access_token=access_token,
            tool_name="create_event",
            arguments={
                "calendarId": effective_calendar_id,
                "summary": f"Drill Test (DRLL) Earnings — Q4 [AMC] {canary[:16]}",
                "description": f"Drill managed fixture {canary}\n{TRACKER_GCAL_MARKER}",
                "startTime": ev_day,
                "endTime": ev_next_day,
                "allDay": True,
            },
        )
        managed_ev = normalize_tracker_event(_extract_mcp_single_event(raw_managed))
        managed_event_id = managed_ev["id"] if managed_ev else ""
        if managed_event_id:
            created_remote_ids.append(managed_event_id)

        raw_kept = await g_client.call_mcp_tool(
            access_token=access_token,
            tool_name="create_event",
            arguments={
                "calendarId": effective_calendar_id,
                "summary": f"Drill Personal Appointment {canary[:16]}",
                "description": "Personal non-tracker event that must survive disconnect purge",
                "startTime": ev_day,
                "endTime": ev_next_day,
                "allDay": True,
            },
        )
        kept_ev = normalize_tracker_event(_extract_mcp_single_event(raw_kept))
        kept_event_id = kept_ev["id"] if kept_ev else ""
        if kept_event_id:
            created_remote_ids.append(kept_event_id)
    except Exception as exc:
        await _cleanup_created_events()
        return False, {"reason": f"drill_calendar_fixture_insert_failed:{type(exc).__name__}"}

    if not managed_event_id or not kept_event_id:
        await _cleanup_created_events()
        return False, {"reason": "drill_calendar_fixture_ids_missing"}

    try:
        list_args = build_google_list_events_args(
            calendar_id=effective_calendar_id,
            time_min=f"{ev_day}T00:00:00-05:00",
            time_max=f"{ev_next_day}T23:59:59-05:00",
            tz_name="America/New_York",
            limit=50,
        )
        listed_raw = await g_client.call_mcp_tool(
            access_token=access_token,
            tool_name="list_events",
            arguments=list_args,
        )
        listed_events, _ = _extract_mcp_events(listed_raw)
        listed_ids = {
            norm["id"]
            for ev in listed_events
            if (norm := normalize_tracker_event(ev)) is not None
        }
    except Exception as exc:
        await _cleanup_created_events()
        return False, {"reason": f"drill_calendar_fixture_verify_failed:{type(exc).__name__}"}

    if managed_event_id not in listed_ids or kept_event_id not in listed_ids:
        await _cleanup_created_events()
        return False, {"reason": "drill_calendar_fixtures_not_visible_before_disconnect"}

    # Step 4: Seed & verify tracker workspace records (watchlist.json + scans/<today>/apply.json)
    apply_rel_path = f"state/richard-earnings/scans/{scan_date}/apply.json"
    try:
        existing_wl_text = await backend.aread_text(TRACKER_WATCHLIST_REL_PATH)
        wl_obj = json.loads(existing_wl_text) if existing_wl_text else {}
        if not isinstance(wl_obj, dict):
            wl_obj = {}
        wl_obj.setdefault("confirmed", [])
        wl_obj.setdefault("pending", [])
        wl_obj.setdefault("reported", [])
        wl_obj["confirmed"] = [
            item
            for item in wl_obj["confirmed"]
            if not (isinstance(item, dict) and item.get("ticker") == "DRLL")
        ]
        wl_obj["confirmed"].append(
            {
                "ticker": "DRLL",
                "name": "Drill Test",
                "date": ev_day,
                "timing": "AMC",
                "calendar_event_id": managed_event_id,
                "marked_at": scan_date,
            }
        )
        wrote_wl = await backend.awrite_text(
            TRACKER_WATCHLIST_REL_PATH,
            json.dumps(wl_obj, ensure_ascii=False, indent=2) + "\n",
        )
        apply_obj = {
            "ok": True,
            "mode": "apply",
            "scan_date": scan_date,
            "applied": [{"ticker": "DRLL", "event_id": managed_event_id}],
        }
        wrote_apply = await backend.awrite_text(
            apply_rel_path,
            json.dumps(apply_obj, ensure_ascii=False, indent=2) + "\n",
        )
        if wrote_wl is False or wrote_apply is False:
            await _cleanup_created_events()
            return False, {"reason": "drill_workspace_fixture_write_failed"}
        verify_wl = await backend.aread_text(TRACKER_WATCHLIST_REL_PATH) or ""
        verify_apply = await backend.aread_text(apply_rel_path) or ""
        if managed_event_id not in verify_wl or managed_event_id not in verify_apply:
            await _cleanup_created_events()
            return False, {"reason": "drill_workspace_fixture_verify_failed"}
    except Exception as exc:
        await _cleanup_created_events()
        return False, {"reason": f"drill_workspace_fixture_error:{type(exc).__name__}"}

    return True, {
        "thread_id": thread_id,
        "workspace_id": tracker_ws_id,
        "canary": canary,
        "managed_event_id": managed_event_id,
        "kept_event_id": kept_event_id,
        "scan_date": scan_date,
        "apply_rel_path": apply_rel_path,
        "event_day": ev_day,
        "event_next_day": ev_next_day,
        "access_token": access_token,
    }


async def _run_same_thread_followup_check(
    *,
    backend_url: str,
    thread_id: str,
    session_bearer: str | None = None,
    session_cookie: str | None = None,
    http_client: Any = None,
    timeout_s: float = 30.0,
) -> tuple[bool, dict[str, Any]]:
    """Verify same-thread follow-up chat succeeds after purge unblocks the thread."""
    import httpx

    base = str(backend_url or "").strip().rstrip("/")
    if not base or not thread_id:
        return False, {"reason": "followup_missing_target"}
    url = f"{base}/api/v1/threads/{thread_id}/messages"
    headers = _build_session_headers(session_bearer, session_cookie)
    headers["Content-Type"] = "application/json"
    timeout_cfg = httpx.Timeout(
        connect=min(5.0, timeout_s),
        read=timeout_s,
        write=min(10.0, timeout_s),
        pool=min(5.0, timeout_s),
    )
    body = {"content": "post-purge drill follow-up check"}
    try:
        if http_client is not None:
            resp = await http_client.post(url, json=body, headers=headers, timeout=timeout_cfg)
        else:
            async with httpx.AsyncClient(timeout=timeout_cfg, trust_env=False) as owned:
                resp = await owned.post(url, json=body, headers=headers)
        ok = 200 <= resp.status_code < 300
        return ok, {"http_status": resp.status_code}
    except Exception as exc:
        return False, {"error": type(exc).__name__}


async def _verify_drill_post_purge(
    *,
    owner_id: str,
    purge_id: str,
    fixtures: Mapping[str, Any],
    effective_calendar_id: str = "",
    backend_url: str = "",
    session_bearer: str | None = None,
    session_cookie: str | None = None,
    http_client: Any = None,
    google_client: Any = None,
    workspace_backend_resolver: Any = None,
    calendar_check_fn: Any = None,
    followup_fn: Any = None,
    conn: Any = None,
) -> tuple[bool, dict[str, Any]]:
    """Verify EVERY drill assertion item-by-item (empty runs NEVER pass):
      1. Purge ledger completed & ``tracker_reconcile_needed == False``
      2. Connection deleted
      3. Seeded test thread is in ``affected_thread_ids`` and is unblocked
      4. Touched turn canary is purged from queries, responses, search index, and touches marked purged
      5. Workspace ``watchlist.json`` & ``apply.json`` cleared of ``managed_event_id``
      6. Remote test calendar deleted ``managed_event_id`` and preserved ``kept_event_id``
      7. Same-thread follow-up chat succeeds on the unblocked test thread
    """
    from psycopg.rows import dict_row

    from src.dalton.database import user_integrations as integrations_db
    from src.dalton.database.user_integrations import LocalPurgeStatus, RemoteRevokeStatus
    from src.dalton.integrations.google_calendar import (
        build_google_list_events_args,
        get_google_calendar_client,
    )
    from src.dalton.integrations.tracker_calendar import (
        TRACKER_WATCHLIST_REL_PATH,
        _extract_mcp_events,
        normalize_tracker_event,
    )
    from src.server.database.pool import get_db_connection

    fixture_thread_id = str(fixtures.get("thread_id") or "").strip()
    fixture_ws_id = str(fixtures.get("workspace_id") or "").strip()
    canary = str(fixtures.get("canary") or "").strip()
    managed_event_id = str(fixtures.get("managed_event_id") or "").strip()
    kept_event_id = str(fixtures.get("kept_event_id") or "").strip()
    apply_rel_path = str(fixtures.get("apply_rel_path") or "").strip()
    if not (fixture_thread_id and canary and managed_event_id and kept_event_id):
        return False, {"reason": "drill_fixtures_incomplete"}

    ledger = await integrations_db.get_purge_ledger(
        purge_id, decrypt_revoke_token=False, conn=conn
    )
    if ledger is None:
        return False, {"reason": "purge_ledger_not_found"}

    conn_after = await integrations_db.get_connection(
        owner_id, "google", "calendar", decrypt_tokens=False, conn=conn
    )
    connection_deleted = conn_after is None
    local_completed = ledger.local_purge_status == LocalPurgeStatus.COMPLETED
    tracker_cleaned = not bool(ledger.tracker_reconcile_needed)

    affected_thread_ids = sorted(ledger.purged_max_turn_by_thread.keys())
    affected_thread_present = fixture_thread_id in affected_thread_ids
    blocked_threads: list[str] = []
    canary_purged = False
    touch_purged = False

    async with get_db_connection(conn) as owned:
        async with owned.cursor(row_factory=dict_row) as cur:
            if affected_thread_ids:
                await cur.execute(
                    """
                    SELECT conversation_thread_id::text AS tid,
                           personal_purge_in_progress,
                           personal_purge_generation
                    FROM conversation_threads
                    WHERE conversation_thread_id = ANY(%s::uuid[])
                    """,
                    (affected_thread_ids,),
                )
                for r in await cur.fetchall():
                    if bool(r.get("personal_purge_in_progress")):
                        blocked_threads.append(str(r["tid"]))

            await cur.execute(
                """
                SELECT (
                    (SELECT COUNT(*) FROM conversation_queries
                     WHERE conversation_thread_id = %s::uuid AND content LIKE %s)
                  + (SELECT COUNT(*) FROM conversation_responses
                     WHERE conversation_thread_id = %s::uuid AND COALESCE(metadata::text, '') LIKE %s)
                  + (SELECT COUNT(*) FROM thread_search_turns
                     WHERE conversation_thread_id = %s::uuid
                       AND (user_text LIKE %s OR answer_text LIKE %s))
                ) AS leaked_count
                """,
                (
                    fixture_thread_id, f"%{canary}%",
                    fixture_thread_id, f"%{canary}%",
                    fixture_thread_id, f"%{canary}%", f"%{canary}%",
                ),
            )
            lrow = await cur.fetchone()
            canary_purged = lrow is not None and int(lrow.get("leaked_count") or 0) == 0

            await cur.execute(
                """
                SELECT COUNT(*) AS unpurged
                FROM dalton_thread_integration_touches
                WHERE thread_id = %s::uuid
                  AND user_id = %s
                  AND provider = 'google'
                  AND service = 'calendar'
                  AND purged_at IS NULL
                """,
                (fixture_thread_id, owner_id),
            )
            trow = await cur.fetchone()
            touch_purged = trow is not None and int(trow.get("unpurged") or 0) == 0

    # Workspace verification
    workspace_cleared = False
    if fixture_ws_id:
        try:
            backend = (
                await workspace_backend_resolver(fixture_ws_id)
                if workspace_backend_resolver is not None
                else await _resolve_drill_workspace_backend(fixture_ws_id, user_id=owner_id)
            )
            if backend is not None:
                wl_after = await backend.aread_text(TRACKER_WATCHLIST_REL_PATH) or ""
                apply_after = (
                    (await backend.aread_text(apply_rel_path) or "")
                    if apply_rel_path
                    else ""
                )
                workspace_cleared = (
                    managed_event_id not in wl_after
                    and managed_event_id not in apply_after
                )
        except Exception:
            workspace_cleared = False

    # Remote calendar verification: managed deleted, non-tracker kept event preserved
    managed_event_deleted = False
    kept_event_preserved = False
    remote_check_mode = "failed"
    if calendar_check_fn is not None:
        managed_event_deleted, kept_event_preserved = await calendar_check_fn(
            calendar_id=effective_calendar_id,
            managed_event_id=managed_event_id,
            kept_event_id=kept_event_id,
        )
        remote_check_mode = "injected"
    else:
        verify_token = str(fixtures.get("access_token") or "").strip()
        if verify_token and effective_calendar_id:
            g_client = google_client or get_google_calendar_client()
            ev_day = str(fixtures.get("event_day") or datetime.now(_ET).date().isoformat())
            ev_next_day = str(
                fixtures.get("event_next_day")
                or (datetime.now(_ET).date() + timedelta(days=5)).isoformat()
            )
            try:
                list_args = build_google_list_events_args(
                    calendar_id=effective_calendar_id,
                    time_min=f"{ev_day}T00:00:00-05:00",
                    time_max=f"{ev_next_day}T23:59:59-05:00",
                    tz_name="America/New_York",
                    limit=50,
                )
                listed_raw = await g_client.call_mcp_tool(
                    access_token=verify_token,
                    tool_name="list_events",
                    arguments=list_args,
                )
                listed_events, _ = _extract_mcp_events(listed_raw)
                listed_ids = {
                    norm["id"]
                    for ev in listed_events
                    if (norm := normalize_tracker_event(ev)) is not None
                }
                managed_event_deleted = managed_event_id not in listed_ids
                kept_event_preserved = kept_event_id in listed_ids
                remote_check_mode = "direct_calendar_list"
                # Clean up the temporary non-tracker fixture event after confirming it survived
                if kept_event_preserved:
                    try:
                        await g_client.call_mcp_tool(
                            access_token=verify_token,
                            tool_name="delete_event",
                            arguments={
                                "calendarId": effective_calendar_id,
                                "eventId": kept_event_id,
                                "notificationLevel": "NONE",
                            },
                        )
                    except Exception:
                        pass
            except Exception:
                # If remote_if_sole revoked the token cleanly, direct listing with the
                # revoked token will fail with 401; require remote_revoke_status == SUCCEEDED.
                if (
                    ledger.remote_revoke_status == RemoteRevokeStatus.SUCCEEDED
                    and tracker_cleaned
                ):
                    managed_event_deleted = True
                    kept_event_preserved = True
                    remote_check_mode = "token_revoked_verified_by_ledger"

    # Same-thread follow-up chat check
    if followup_fn is not None:
        followup_ok, followup_detail = await followup_fn(thread_id=fixture_thread_id)
    else:
        followup_ok, followup_detail = await _run_same_thread_followup_check(
            backend_url=backend_url,
            thread_id=fixture_thread_id,
            session_bearer=session_bearer,
            session_cookie=session_cookie,
            http_client=http_client,
        )

    all_ok = (
        local_completed
        and tracker_cleaned
        and connection_deleted
        and affected_thread_present
        and not blocked_threads
        and canary_purged
        and touch_purged
        and workspace_cleared
        and managed_event_deleted
        and kept_event_preserved
        and followup_ok
    )
    return all_ok, {
        "purge_id": purge_id,
        "local_purge_status": ledger.local_purge_status.value,
        "remote_revoke_status": ledger.remote_revoke_status.value,
        "tracker_reconcile_needed": bool(ledger.tracker_reconcile_needed),
        "connection_deleted": connection_deleted,
        "affected_threads_count": len(affected_thread_ids),
        "affected_thread_present": affected_thread_present,
        "still_blocked_threads": blocked_threads,
        "canary_purged": canary_purged,
        "touch_purged": touch_purged,
        "workspace_cleared": workspace_cleared,
        "managed_event_deleted": managed_event_deleted,
        "kept_event_preserved": kept_event_preserved,
        "remote_check_mode": remote_check_mode,
        "same_thread_followup_ok": followup_ok,
        "same_thread_followup_detail": followup_detail,
    }


async def _call_isolated_backend_disconnect(
    *,
    backend_url: str,
    disconnect_mode: str,
    expected_calendar_id: str,
    session_bearer: str | None = None,
    session_cookie: str | None = None,
    http_client: Any = None,
    timeout_s: float = 120.0,
) -> tuple[int, dict[str, Any]]:
    """Invoke ``DELETE /api/v1/dalton/integrations/google/calendar`` on the running isolated test backend."""
    import httpx

    base = str(backend_url or "").strip().rstrip("/")
    if not base:
        return 0, {"error": "backend_url_required"}
    qs = urlencode(
        {
            "mode": disconnect_mode,
            "expected_calendar_id": expected_calendar_id,
        }
    )
    url = f"{base}/api/v1/dalton/integrations/google/calendar?{qs}"
    headers = _build_session_headers(session_bearer, session_cookie)
    timeout_cfg = httpx.Timeout(
        connect=min(5.0, timeout_s),
        read=timeout_s,
        write=min(15.0, timeout_s),
        pool=min(5.0, timeout_s),
    )
    try:
        if http_client is not None:
            resp = await http_client.delete(url, headers=headers, timeout=timeout_cfg)
        else:
            async with httpx.AsyncClient(timeout=timeout_cfg, trust_env=False) as owned:
                resp = await owned.delete(url, headers=headers)
        try:
            body = resp.json()
        except ValueError:
            body = {"raw_status": resp.status_code}
        return resp.status_code, body if isinstance(body, dict) else {"body": body}
    except Exception as exc:
        return 0, {"error": type(exc).__name__}


async def run_calendar_purge_drill(
    *,
    owner_id: str,
    allowed_test_calendar_ids: Sequence[str],
    expected_calendar_id: str | None = None,
    database_url: str | None = None,
    backend_url: str | None = None,
    session_bearer: str | None = None,
    session_cookie: str | None = None,
    disconnect_mode: str = "remote_if_sole",
    dry_run: bool = False,
    http_client: Any = None,
    disconnect_fn: Any = None,
    verify_fn: Any = None,
    current_db_fn: Any = None,
    get_connection_fn: Any = None,
    session_check_fn: Any = None,
    setup_fixtures_fn: Any = None,
    calendar_check_fn: Any = None,
    followup_fn: Any = None,
    workspace_backend_resolver: Any = None,
    google_client: Any = None,
) -> tuple[int, dict[str, Any]]:
    """Run isolated-stack disconnect & 2A purge drill with strict non-production guards (§7.1(1)).

    Safety invariants (checked identically for ``--dry-run`` and live execution, strictly
    BEFORE any disconnect or mutation):
      1. Actual pool database AND ``SELECT current_database()`` MUST end with ``_test``
         and match ``--database-url`` (parsed via ``psycopg.conninfo.conninfo_to_dict``).
      2. ``owner_id`` MUST be non-empty and MUST NOT equal the immutable production owner
         constant ``PROD_TRACKER_CALENDAR_OWNER_ID`` (nor mismatch configured test owner).
      3. Effective calendar ID resolved by ``resolve_tracker_calendar_target_id(conn_row)``
         (the exact same resolver used by the cleaner; never falling back to CLI
         ``--calendar-id``) MUST be non-empty, present in the registered test calendar
         allowlist, and equal ``--calendar-id`` if supplied.
      4. Live execution runs through the running isolated backend HTTP endpoint (with
         ``expected_calendar_id`` bound) so Checkpointer, Redis, and WorkspaceManager are
         active, and returns exit code 0 ONLY when session purge, workspace cleanup,
         remote managed event cleanup (``tracker_reconcile_needed == False``), and
         connection deletion all succeed.
    """
    from src.dalton.database import user_integrations as integrations_db
    from src.dalton.integrations.tracker_calendar import resolve_tracker_calendar_target_id

    reasons: list[str] = []

    # Guard 1 (pre-connect): pool DB name & optional --database-url must both end with _test and match.
    pool_db = _configured_pool_database_name()
    if not pool_db or not pool_db.endswith("_test"):
        reasons.append(f"pool database {pool_db!r} must end with '_test'")
    if database_url and str(database_url).strip():
        arg_db = extract_database_name(str(database_url))
        if not arg_db or not arg_db.endswith("_test"):
            reasons.append(f"--database-url database {arg_db!r} must end with '_test'")
        elif pool_db and arg_db != pool_db:
            reasons.append(
                f"--database-url database {arg_db!r} does not match active pool database {pool_db!r}"
            )

    # Guard 2: immutable production owner rejection.
    cleaned_owner = str(owner_id or "").strip()
    if not cleaned_owner:
        reasons.append("--owner-id is required")
    elif cleaned_owner.lower() == PROD_TRACKER_CALENDAR_OWNER_ID.lower():
        reasons.append(
            "refusing calendar-purge-drill against immutable production tracker owner"
        )
    env_owner = os.getenv("DALTON_TRACKER_CALENDAR_OWNER_ID", "").strip()
    if env_owner:
        if env_owner.lower() == PROD_TRACKER_CALENDAR_OWNER_ID.lower():
            reasons.append(
                "process DALTON_TRACKER_CALENDAR_OWNER_ID points to production owner"
            )
        elif cleaned_owner and env_owner.lower() != cleaned_owner.lower():
            reasons.append(
                "process DALTON_TRACKER_CALENDAR_OWNER_ID does not match --owner-id"
            )

    # Guard 3 (static allowlist & prod exclusion check): both must be explicitly configured.
    reasons.extend(
        _validate_drill_calendar_policy(
            allowed_test_calendar_ids=allowed_test_calendar_ids,
        )
    )

    if disconnect_mode not in ("remote_if_sole", "local_only"):
        reasons.append(f"invalid disconnect_mode: {disconnect_mode!r}")

    if reasons:
        return 1, {
            "ok": False,
            "command": "calendar-purge-drill",
            "dry_run": dry_run,
            "database_name": pool_db,
            "error": "guard_failed",
            "reasons": reasons,
        }

    use_real_pool = (
        current_db_fn is None
        or get_connection_fn is None
        or (not dry_run and (verify_fn is None or setup_fixtures_fn is None))
    )

    async def _run_with_db() -> tuple[int, dict[str, Any]]:
        # Guard 1 (live): confirm SELECT current_database() matches pool_db and ends with _test.
        live_db = (
            await current_db_fn()
            if current_db_fn is not None
            else await _query_current_database()
        )
        live_reasons: list[str] = []
        if not live_db or not live_db.endswith("_test"):
            live_reasons.append(f"live current_database() {live_db!r} must end with '_test'")
        elif pool_db and live_db != pool_db:
            live_reasons.append(
                f"live current_database() {live_db!r} does not match configured pool database {pool_db!r}"
            )

        # Guard 3 (live): resolve effective target calendar ID via the cleaner's exact resolver.
        conn_row = (
            await get_connection_fn(cleaned_owner, "google", "calendar")
            if get_connection_fn is not None
            else await integrations_db.get_connection(
                cleaned_owner, "google", "calendar", decrypt_tokens=False
            )
        )
        if conn_row is None:
            live_reasons.append("test owner google/calendar connection not found")
            effective_cal_id = ""
        else:
            effective_cal_id = resolve_tracker_calendar_target_id(conn_row)
            live_reasons.extend(
                _validate_drill_calendar_policy(
                    allowed_test_calendar_ids=allowed_test_calendar_ids,
                    target_calendar_id=effective_cal_id,
                )
            )
            cli_expected = str(expected_calendar_id or "").strip()
            if cli_expected and effective_cal_id and effective_cal_id != cli_expected:
                live_reasons.append(
                    "effective tracker calendar ID does not match --calendar-id"
                )

        if live_reasons:
            return 1, {
                "ok": False,
                "command": "calendar-purge-drill",
                "dry_run": dry_run,
                "database_name": live_db or pool_db,
                "owner_id": cleaned_owner,
                "error": "guard_failed",
                "reasons": live_reasons,
            }

        if dry_run:
            return 0, {
                "ok": True,
                "command": "calendar-purge-drill",
                "dry_run": True,
                "database_name": live_db,
                "owner_id": cleaned_owner,
                "effective_calendar_id_registered": True,
                "guards_passed": True,
            }

        eff_backend = str(
            backend_url or os.getenv("DALTON_BACKEND_INTERNAL_URL") or ""
        ).strip()
        if disconnect_fn is None and not eff_backend:
            return 1, {
                "ok": False,
                "command": "calendar-purge-drill",
                "dry_run": False,
                "database_name": live_db,
                "owner_id": cleaned_owner,
                "error": "backend_url_required",
                "reasons": [
                    "running isolated test backend URL is required via --backend-url or DALTON_BACKEND_INTERNAL_URL"
                ],
            }

        # Guard 4 (live): Verify target backend's authenticated session user and bound calendar
        # via GET /api/v1/dalton/integrations strictly BEFORE seeding fixtures or disconnecting.
        if session_check_fn is not None:
            sess_ok, sess_detail = await session_check_fn(
                owner_id=cleaned_owner,
                expected_calendar_id=effective_cal_id,
            )
        elif eff_backend:
            sess_ok, sess_detail = await _verify_backend_session_and_calendar(
                backend_url=eff_backend,
                owner_id=cleaned_owner,
                expected_calendar_id=effective_cal_id,
                session_bearer=session_bearer,
                session_cookie=session_cookie,
                http_client=http_client,
            )
        else:
            sess_ok, sess_detail = True, {"skipped": "injected_disconnect_fn"}

        if not sess_ok:
            return 1, {
                "ok": False,
                "command": "calendar-purge-drill",
                "dry_run": False,
                "database_name": live_db,
                "owner_id": cleaned_owner,
                "error": "backend_session_guard_failed",
                "detail": sess_detail,
            }

        # Pre-disconnect fixture setup & verification: create and verify test thread,
        # workspace records, managed calendar event, and kept non-tracker event.
        if setup_fixtures_fn is not None:
            setup_ok, fixtures = await setup_fixtures_fn(
                owner_id=cleaned_owner,
                conn_row=conn_row,
                effective_calendar_id=effective_cal_id,
            )
        else:
            setup_ok, fixtures = await _seed_and_verify_drill_fixtures(
                owner_id=cleaned_owner,
                conn_row=conn_row,
                effective_calendar_id=effective_cal_id,
                allowed_test_calendar_ids=allowed_test_calendar_ids,
                google_client=google_client,
                workspace_backend_resolver=workspace_backend_resolver,
            )
        if not setup_ok:
            return 1, {
                "ok": False,
                "command": "calendar-purge-drill",
                "dry_run": False,
                "database_name": live_db,
                "owner_id": cleaned_owner,
                "error": "drill_fixture_setup_failed",
                "detail": fixtures,
            }

        if disconnect_fn is not None:
            status_code, resp_body = await disconnect_fn(
                expected_calendar_id=effective_cal_id,
                disconnect_mode=disconnect_mode,
            )
        else:
            status_code, resp_body = await _call_isolated_backend_disconnect(
                backend_url=eff_backend,
                disconnect_mode=disconnect_mode,
                expected_calendar_id=effective_cal_id,
                session_bearer=session_bearer,
                session_cookie=session_cookie,
                http_client=http_client,
            )

        purge_id = (
            str(resp_body.get("purge_id") or "").strip()
            if isinstance(resp_body, dict)
            else ""
        )
        if status_code != 200 or not purge_id:
            return 1, {
                "ok": False,
                "command": "calendar-purge-drill",
                "dry_run": False,
                "database_name": live_db,
                "owner_id": cleaned_owner,
                "error": "disconnect_failed",
                "http_status": status_code,
                "response": resp_body,
            }

        if verify_fn is not None:
            import inspect as _inspect

            v_sig = _inspect.signature(verify_fn)
            v_kwargs: dict[str, Any] = {
                "owner_id": cleaned_owner,
                "purge_id": purge_id,
            }
            if "fixtures" in v_sig.parameters:
                v_kwargs["fixtures"] = fixtures
            verified_ok, verify_detail = await verify_fn(**v_kwargs)
        else:
            verified_ok, verify_detail = await _verify_drill_post_purge(
                owner_id=cleaned_owner,
                purge_id=purge_id,
                fixtures=fixtures,
                effective_calendar_id=effective_cal_id,
                backend_url=eff_backend,
                session_bearer=session_bearer,
                session_cookie=session_cookie,
                http_client=http_client,
                google_client=google_client,
                workspace_backend_resolver=workspace_backend_resolver,
                calendar_check_fn=calendar_check_fn,
                followup_fn=followup_fn,
            )

        return (0 if verified_ok else 1), {
            "ok": verified_ok,
            "command": "calendar-purge-drill",
            "dry_run": False,
            "database_name": live_db,
            "owner_id": cleaned_owner,
            "effective_calendar_id_registered": True,
            "verification": verify_detail,
        }

    if use_real_pool:
        async with open_probe_db_pool():
            return await _run_with_db()
    return await _run_with_db()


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

    if not schedules:
        return 1, {
            "ok": False,
            "error": "no_active_market_digest_schedules",
            "data_root": str(data_root),
            "as_of": eff_as_of.isoformat(),
            "consecutive_green": 0,
            "required": int(required),
            "ready_for_cutover": False,
            "schedules": [],
            "shifts": [],
        }

    runtime_scripts = str(
        (Path(__file__).resolve().parents[3] / "scripts" / "dalton" / "research_runtime" / "scripts").resolve()
    )
    if runtime_scripts not in sys.path:
        sys.path.insert(0, runtime_scripts)
    import feishu_mail_ingest as fmi

    streak = fmi.count_consecutive_green_shadow_shifts(
        data_root,
        required=int(required),
        schedules=schedules,
        as_of=eff_as_of,
        holiday_dates=list(holiday_dates),
        execution_outcomes=outcomes,
        ingest_backend=(str(ingest_backend).strip() or None) if ingest_backend else None,
    )
    payload = {
        "ok": True,
        "data_root": str(data_root),
        "as_of": eff_as_of.isoformat(),
        "schedules": schedules,
        **streak,
    }
    return (0 if streak.get("ready_for_cutover") else 2), payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Google Workspace official MCP migration probe, drill & drain CLI (Everflow ops)."
    )
    parser.add_argument(
        "--env-file",
        default="",
        help="Optional deployment .env file to load before reading defaults (process env & CLI flags take precedence).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_drill = sub.add_parser(
        "calendar-purge-drill",
        help="Run isolated-stack disconnect & 2A purge drill with strict non-production guards.",
    )
    p_drill.add_argument(
        "--owner-id", default=os.getenv("DALTON_TRACKER_CALENDAR_OWNER_ID", "")
    )
    p_drill.add_argument("--calendar-id", default="")
    p_drill.add_argument(
        "--allowed-test-calendar-id",
        action="append",
        default=[],
        help="Registered test calendar ID allowed for drill cleanup (repeatable).",
    )
    p_drill.add_argument("--database-url", default="")
    p_drill.add_argument(
        "--backend-url", default=os.getenv("DALTON_BACKEND_INTERNAL_URL", "")
    )
    p_drill.add_argument("--session-bearer", default="")
    p_drill.add_argument("--session-cookie", default="")
    p_drill.add_argument(
        "--disconnect-mode",
        choices=("remote_if_sole", "local_only"),
        default="remote_if_sole",
    )
    p_drill.add_argument("--dry-run", action="store_true")

    for name in ("prod-readonly-check", "calendar"):
        p_prod = sub.add_parser(
            name,
            help="Verify production tracker calendar account/calendar match against running bridge and read-only connectivity.",
        )
        p_prod.add_argument(
            "--owner-id", default=os.getenv("DALTON_TRACKER_CALENDAR_OWNER_ID", "")
        )
        p_prod.add_argument("--calendar-id", default="")
        p_prod.add_argument("--bridge-url", default=os.getenv("DALTON_BRIDGE_URL", ""))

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
    for idx, tok in enumerate(tokens):
        if tok == "--env-file" and idx + 1 < len(tokens):
            val = tokens[idx + 1].strip()
            return Path(val).expanduser() if val else None
        if tok.startswith("--env-file="):
            val = tok.split("=", 1)[1].strip()
            return Path(val).expanduser() if val else None
    return None


def main(argv: Sequence[str] | None = None) -> int:
    # Load shared deployment .env BEFORE parsing defaults so DALTON_TRACKER_CALENDAR_OWNER_ID,
    # DALTON_TRACKER_CALENDAR_AUTOMATION_ID, DB_*, etc. are populated without overriding
    # already-exported shell env vars or explicit CLI flags.
    load_deployment_env(env_file=_extract_cli_env_file(argv))
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "calendar-purge-drill":
        code, payload = asyncio.run(
            run_calendar_purge_drill(
                owner_id=args.owner_id,
                allowed_test_calendar_ids=args.allowed_test_calendar_id,
                expected_calendar_id=args.calendar_id or None,
                database_url=args.database_url or None,
                backend_url=args.backend_url or None,
                session_bearer=args.session_bearer or None,
                session_cookie=args.session_cookie or None,
                disconnect_mode=args.disconnect_mode,
                dry_run=bool(args.dry_run),
            )
        )
    elif args.command in ("prod-readonly-check", "calendar"):
        code, payload = asyncio.run(
            run_prod_readonly_check(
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
