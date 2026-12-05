"""Shared legacy bridge helpers reused by both `researchdata_bridge.py` and Batch 4 host connectors.

Centralizes battle-tested parsing, normalization, environment filtering, process-group reaping,
path resolution, financial error sanitization, company alias resolution, and AlphaEngine usage
ledger formatting so the legacy bridge (`:8960`) and research host (`:8951`) execute one
identical implementation. Excluded from Standalone Core releases via `scripts/dalton/research_runtime/`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
import csv
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import time
from typing import Any
import urllib.parse
from zoneinfo import ZoneInfo

_RUNTIME_DIR = str(Path(__file__).resolve().parent)
_SCRIPTS_DALTON_DIR = str(Path(__file__).resolve().parent.parent)
for _p in (_RUNTIME_DIR, _SCRIPTS_DALTON_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from scripts.dalton import bridge_subprocess_env as _bridge_subprocess_env
except ImportError:
    import bridge_subprocess_env as _bridge_subprocess_env  # type: ignore[no-redef]

try:
    from scripts.dalton import log_redaction as _log_redaction
except ImportError:
    import log_redaction as _log_redaction  # type: ignore[no-redef]


# ---------------------------------------------------------------------------
# 1. Node CLI executable path resolution (`tmeet`, `gws`, `xreach`)
# ---------------------------------------------------------------------------


def default_node_tool_bin(
    tool_name: str,
    *,
    research_home: Path,
) -> Path:
    """Resolve default path for Node CLI tools (`xreach`, `tmeet`, `gws`).

    Search order matches legacy bridge:
    1. `<research_home>/tools/node/bin/<tool_name>`
    2. `/opt/homebrew/bin/<tool_name>`
    3. `shutil.which(<tool_name>)`
    Fallback: `<research_home>/tools/node/bin/<tool_name>` (unresolved if absent).
    """
    default_cand = (Path(research_home).expanduser() / "tools" / "node" / "bin" / tool_name).expanduser()
    candidates: list[Path] = [
        default_cand,
        Path("/opt/homebrew/bin") / tool_name,
    ]
    which_hit = shutil.which(tool_name)
    if which_hit:
        candidates.append(Path(which_hit))
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.expanduser().resolve()
    return default_cand


def resolve_node_tool_bin(
    tool_name: str,
    *,
    env_var: str,
    research_home: Path,
    environ: Mapping[str, str] | None = None,
    explicit: Path | str | None = None,
) -> Path:
    """Resolve Node CLI binary honoring explicit arg -> env var -> `default_node_tool_bin`."""
    if explicit is not None and str(explicit).strip():
        return Path(explicit).expanduser().resolve()
    src = os.environ if environ is None else environ
    raw_env = str(src.get(env_var) or "").strip()
    if raw_env:
        return Path(raw_env).expanduser().resolve()
    return default_node_tool_bin(tool_name, research_home=research_home).expanduser().resolve()


# ---------------------------------------------------------------------------
# 2. Process-group liveness & termination / reaping
# ---------------------------------------------------------------------------


def pg_is_alive(pgid: int) -> bool:
    """Return True if process group `pgid` still has at least one live member."""
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def kill_process_group(pgid: int) -> None:
    """Force-terminate an entire subprocess process group."""
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


async def reap_process(proc: Any) -> None:
    """Wait for a killed subprocess to exit even if this task is cancelled meanwhile."""
    waiter = asyncio.ensure_future(proc.wait())
    cancelled = False
    while not waiter.done():
        try:
            await asyncio.shield(waiter)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    if cancelled:
        raise asyncio.CancelledError()


async def terminate_and_reap_process(
    proc: Any, *, term_timeout_s: float = 2.0
) -> None:
    """Send SIGTERM to the subprocess process group first, wait up to `term_timeout_s` for
    BOTH leader AND all process-group children to exit, then SIGKILL and reap.

    Handles the case where the process-group leader has already exited (`proc.returncode` is set)
    while descendant processes remain alive in the same process group.
    """
    cancelled = False
    pid = getattr(proc, "pid", None)
    has_pgid = isinstance(pid, int) and pid > 0
    pg_alive = False
    sent_pg_term = False

    if has_pgid:
        try:
            os.killpg(pid, signal.SIGTERM)
            sent_pg_term = True
            pg_alive = True
        except ProcessLookupError:
            sent_pg_term = True
            pg_alive = False
        except OSError:
            sent_pg_term = False

    leader_alive = not isinstance(getattr(proc, "returncode", None), int)
    if not sent_pg_term and leader_alive:
        try:
            proc.terminate()
        except ProcessLookupError:
            leader_alive = False

    if leader_alive or pg_alive:
        deadline = time.monotonic() + max(0.0, float(term_timeout_s))
        waiter = asyncio.ensure_future(proc.wait()) if leader_alive else None
        timed_out = False

        if waiter is not None:
            while not waiter.done():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    await asyncio.wait_for(asyncio.shield(waiter), timeout=remaining)
                except asyncio.TimeoutError:
                    timed_out = not waiter.done()
                    break
                except asyncio.CancelledError:
                    cancelled = True
                except Exception:
                    break

        group_only_kill = not leader_alive
        if not timed_out and has_pgid and pg_alive:
            while pg_is_alive(pid):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    group_only_kill = True
                    break
                try:
                    await asyncio.sleep(min(0.02, remaining))
                except asyncio.CancelledError:
                    cancelled = True
                    timed_out = pg_is_alive(pid)
                    group_only_kill = timed_out
                    break
            else:
                pg_alive = False

        if timed_out or (waiter is not None and not waiter.done()) or (has_pgid and pg_alive):
            sent_pg_kill = False
            if has_pgid:
                try:
                    os.killpg(pid, signal.SIGKILL)
                    sent_pg_kill = True
                except ProcessLookupError:
                    sent_pg_kill = True
                except OSError:
                    sent_pg_kill = False
            if not sent_pg_kill and not isinstance(getattr(proc, "returncode", None), int):
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            try:
                await reap_process(proc)
            except asyncio.CancelledError:
                cancelled = True
            # When the leader had already exited before SIGKILL, reap_process is a no-op;
            # poll the process group briefly so orphaned descendants finish dying before return.
            if has_pgid and group_only_kill:
                kill_deadline = time.monotonic() + 2.0
                while pg_is_alive(pid) and time.monotonic() < kill_deadline:
                    try:
                        await asyncio.sleep(0.02)
                    except asyncio.CancelledError:
                        cancelled = True
                        break
            if cancelled:
                raise asyncio.CancelledError()
            return

    try:
        await reap_process(proc)
    except asyncio.CancelledError:
        cancelled = True
    if cancelled:
        raise asyncio.CancelledError()


# ---------------------------------------------------------------------------
# 3. Private credential lookup & community subprocess env filtering
# ---------------------------------------------------------------------------


def default_private_cred_files(environ: Mapping[str, str] | None = None) -> tuple[Path, ...]:
    """Return ordered candidate host/bridge private env files for host-side credential lookup."""
    src = os.environ if environ is None else environ
    files: list[Path] = []
    seen: set[str] = set()

    def _add(raw: str | Path | None) -> None:
        if raw is None:
            return
        text = str(raw).strip()
        if not text:
            return
        p = Path(text).expanduser()
        key = str(p)
        if key not in seen:
            seen.add(key)
            files.append(p)

    _add(src.get("DALTON_RESEARCH_HOST_ENV_FILE"))
    _add(src.get("DALTON_BRIDGE_ENV_FILE"))
    home_cfg = Path.home() / ".config" / "dalton"
    _add(home_cfg / "research-host.env")
    _add(home_cfg / "researchdata-bridge.env")
    return tuple(files)


def read_private_credential(
    key: str,
    *,
    environ: Mapping[str, str] | None = None,
    env_files: Sequence[Path | str | None] = (),
) -> str:
    """Read a host-side private credential key from candidate env files first, then `environ`."""
    target = str(key or "").strip()
    if not target:
        return ""
    for raw_f in env_files:
        if raw_f is None:
            continue
        p = Path(raw_f).expanduser()
        if p.is_file():
            vals = _bridge_subprocess_env.parse_env_file_dict(p)
            found = str(vals.get(target) or "").strip()
            if found:
                return found
    src = os.environ if environ is None else environ
    return str(src.get(target) or "").strip()


def build_community_subprocess_env(
    base_env: Mapping[str, str],
    *,
    allow_firecrawl: bool = False,
    env_files: Sequence[Path | str | None] = (),
    extra_drop_keys: Sequence[str] = (),
    strip_host_prefixes: bool = False,
    fallback_proxy: str = "",
) -> dict[str, str]:
    """Build sanitized subprocess env for community tools (shared by legacy bridge & host connector)."""
    extra_env: dict[str, str] = {}
    allow_keys: tuple[str, ...] = ()
    if allow_firecrawl:
        fc_key = read_private_credential(
            "FIRECRAWL_API_KEY",
            environ=base_env,
            env_files=env_files,
        )
        if fc_key:
            extra_env["FIRECRAWL_API_KEY"] = fc_key
        allow_keys = ("FIRECRAWL_API_KEY",)

    filtered = _bridge_subprocess_env.build_nonarchive_subprocess_env(
        base_env,
        extra_env=extra_env,
        drop_keys=tuple(extra_drop_keys),
        allow_keys=allow_keys,
    )
    env: dict[str, str] = {}
    for k, v in filtered.items():
        if k == "CLAUDECODE" or k.startswith("CLAUDE_CODE_"):
            continue
        if strip_host_prefixes and (
            k.startswith("DALTON_RESEARCH_HOST_")
            or k.startswith("GUIDEPOINT_")
            or k.startswith("ALPHAENGINE_")
        ):
            continue
        env[k] = v

    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["LAST30DAYS_ALLOW_ENGINE_PLAN"] = "1"
    env["FROM_BROWSER"] = "off"
    existing_excl = env.get("EXCLUDE_SOURCES", "").strip()
    excl_parts = [p.strip() for p in existing_excl.split(",") if p.strip()]
    if "reddit" not in [p.lower() for p in excl_parts]:
        excl_parts.append("reddit")
    env["EXCLUDE_SOURCES"] = ",".join(excl_parts)

    has_proxy = any(
        bool(env.get(pk, "").strip())
        for pk in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")
    )
    if not has_proxy:
        proxy = str(fallback_proxy or base_env.get("DALTON_BRIDGE_SUBPROCESS_PROXY") or "").strip()
        if proxy:
            env["http_proxy"] = proxy
            env["https_proxy"] = proxy
            env["HTTP_PROXY"] = proxy
            env["HTTPS_PROXY"] = proxy
            env["ALL_PROXY"] = proxy
    return env


# ---------------------------------------------------------------------------
# 4. `tmeet` CLI validation, field whitelist, minute/paragraph projection
# ---------------------------------------------------------------------------

TMEET_SHANGHAI = ZoneInfo("Asia/Shanghai")
TMEET_PAGE_SIZE = 30
TMEET_PAGE_CAP = 10
TMEET_DEFAULT_LIMIT = 50
TMEET_MAX_LIMIT = 100
TMEET_QUERY_MAX = 200
TMEET_ACTIONS = ("minutes", "todos", "transcript")
TMEET_RECORD_KEYS = (
    "meeting_record_id",
    "record_file_id",
    "file_type",
    "subject",
    "meeting_start_time",
    "record_start_time",
    "record_end_time",
    "duration_seconds",
    "has_smart_minutes",
    "has_transcript_content",
)
TMEET_FILE_ID_RE = re.compile(r"^[0-9]{1,32}$")
TMEET_PAGE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~+/-]{1,512}$")
TMEET_LANG_RE = re.compile(r"^[a-z]{2}(?:-[A-Za-z0-9]{2,8})?$")
TMEET_PID_RE = re.compile(r"^[0-9]{1,12}$")
TMEET_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TMEET_NOT_LOGGED_RE = re.compile(
    r"not\s+logged\s+in|login\s+required|unauthorized|token\s+expired|未登录|请先登录|登录已过期",
    re.IGNORECASE,
)
TMEET_LOGGED_IN_RE = re.compile(r"(?<!not\s)logged\s+in|已登录", re.IGNORECASE)
TMEET_DAYS_RE = re.compile(r"(\d+)\s*days?|剩余\s*(\d+)\s*天", re.IGNORECASE)
TMEET_EXPIRY_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})")
TMEET_HINT_MISSING = "宿主机上没有 tmeet 可执行文件。请检查 DALTON_TMEET_BIN。"
TMEET_HINT_LOGIN = "需要在宿主机重新登录 tmeet。本路由不提供登录。"
TMEET_HINT_CONTRACT = "tmeet 的输出不再是约定结构（非 JSON，或出现 unknown command）。请核对 CLI 是否仍为 v1.1.0。"
TMEET_HINT_TIMEOUT = "tmeet 调用超时。可稍后重试同一次只读查询。"
TMEET_HINT_ACTION = "record_content 的 action 只能是 minutes、todos、transcript。"
TMEET_HINT_FILE_ID = "record_file_id 只能是 1 到 32 位数字。"
TMEET_HINT_ORDER = "start 必须不晚于 end。"
TMEET_HINT_TRUNCATED = "已达到 10 页上限，结果可能不完整。请缩小 start/end 后重试。"


def _default_sanitize_stderr(text: str, max_len: int = 500) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    for pat, repl in _log_redaction.STDERR_SECRET_PATTERNS:
        raw = pat.sub(repl, raw)
    if len(raw) > max_len:
        raw = raw[-max_len:]
    return raw.strip()


def tmeet_failure(
    status: str,
    error_code: str,
    hint: str,
    category: str,
    *,
    error: str | None = None,
    stderr: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "status": status,
        "error_code": error_code,
        "error_category": category,
        "error": error or hint,
        "hint": hint,
        "_tmeet_hint": hint,
        "data": None,
    }
    if stderr:
        payload["stderr"] = stderr
    return payload


def tmeet_param_error(
    hint: str,
    *,
    error_code: str = "invalid_arguments",
    error: str | None = None,
) -> dict[str, Any]:
    return tmeet_failure(
        "invalid_arguments",
        error_code,
        hint,
        "参数错误",
        error=error or hint,
    )


def tmeet_shanghai_iso(value: Any, *, end: bool) -> str:
    """Convert a date or ISO timestamp to an Asia/Shanghai `+08:00` wall clock."""
    text = str(value).strip() if value is not None else ""
    if not text or not isinstance(value, str):
        raise ValueError("bad time")
    if TMEET_DATE_ONLY_RE.fullmatch(text):
        clock = "23:59:59" if end else "00:00:00"
        return f"{text}T{clock}+08:00"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("bad time") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TMEET_SHANGHAI)
    else:
        parsed = parsed.astimezone(TMEET_SHANGHAI)
    return parsed.replace(microsecond=0).isoformat()


def tmeet_refresh_days(text: str, *, today: date | None = None) -> int | None:
    """Read a remaining-day count, else an expiry date minus Shanghai today."""
    refresh_lines = [ln for ln in text.splitlines() if re.search(r"refresh|刷新", ln, re.IGNORECASE)]
    if refresh_lines:
        text = "\n".join(refresh_lines)
        compact = re.search(r"remaining\s+(\d+)d\b", text, re.IGNORECASE)
        if compact:
            return int(compact.group(1))
    match = TMEET_DAYS_RE.search(text)
    if match:
        raw = match.group(1) or match.group(2)
        return int(raw)
    expiry = TMEET_EXPIRY_RE.search(text)
    if expiry is None:
        return None
    current = today or datetime.now(TMEET_SHANGHAI).date()
    return (date.fromisoformat(expiry.group(1)) - current).days


def tmeet_parse_json(text: str) -> dict[str, Any] | None:
    raw = text.strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict):
        return parsed
    for line in reversed(raw.splitlines()):
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def tmeet_cli_text_failure(
    stdout_text: str,
    stderr_text: str,
    *,
    sanitize_stderr_fn: Callable[[str], str] | None = None,
) -> dict[str, Any] | None:
    """Classify a non-JSON or failed CLI response. JSON bodies are not scanned for login words."""
    parsed = tmeet_parse_json(stdout_text)
    scan = stderr_text if isinstance(parsed, dict) else f"{stdout_text}\n{stderr_text}"
    if TMEET_NOT_LOGGED_RE.search(scan):
        return tmeet_failure("not_logged_in", "not_logged_in", TMEET_HINT_LOGIN, "权限或额度")
    if "unknown command" in scan.lower():
        san = sanitize_stderr_fn or _default_sanitize_stderr
        return tmeet_failure(
            "cli_contract_changed",
            "cli_contract_changed",
            TMEET_HINT_CONTRACT,
            "上游不可用",
            stderr=san(stderr_text) or None,
        )
    return None


def tmeet_limit(value: Any, *, default: int | None) -> int | None:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("bad limit")
    if value < 1 or value > TMEET_MAX_LIMIT:
        raise ValueError("bad limit")
    return value


def tmeet_copy_record(raw: dict[str, Any]) -> dict[str, Any]:
    copied: dict[str, Any] = {}
    for key in TMEET_RECORD_KEYS:
        if key not in raw:
            continue
        val = raw[key]
        if key in ("has_smart_minutes", "has_transcript_content"):
            if isinstance(val, bool):
                copied[key] = val
            continue
        if key == "duration_seconds":
            if isinstance(val, int) and not isinstance(val, bool):
                copied[key] = val
            continue
        if isinstance(val, str):
            copied[key] = val
    return copied


def tmeet_strip_avatar(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: tmeet_strip_avatar(item) for key, item in value.items() if key != "avatar_url"}
    if isinstance(value, list):
        return [tmeet_strip_avatar(item) for item in value]
    return value


def tmeet_executor_nicks(item: dict[str, Any]) -> list[str]:
    found: list[str] = []
    executors = item.get("executor_list")
    if not isinstance(executors, list):
        return found
    for person in executors:
        if not isinstance(person, dict):
            continue
        nick = person.get("nick")
        if isinstance(nick, str) and nick.strip():
            found.append(nick.strip())
    return found


def tmeet_todo_items(raw_list: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not isinstance(raw_list, list):
        return items
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        items.append(
            {
                "content": content if isinstance(content, str) else ("" if content is None else str(content)),
                "executors": tmeet_executor_nicks(item),
            }
        )
    return items


def tmeet_message_success(parsed: dict[str, Any]) -> bool:
    message = parsed.get("message")
    return isinstance(message, str) and message.strip().lower() == "success"


def tmeet_content_ok(parsed: dict[str, Any], action: str) -> bool:
    """Success is `message == success` and object or null `data`."""
    if action not in TMEET_ACTIONS or not tmeet_message_success(parsed):
        return False
    if "data" not in parsed:
        return False
    data = parsed.get("data")
    return data is None or isinstance(data, dict)


def tmeet_minutes_view(parsed: dict[str, Any], *, action: str, record_file_id: str) -> dict[str, Any]:
    data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
    if action == "todos":
        return {
            "action": action,
            "record_file_id": record_file_id,
            "todos": tmeet_todo_items(data.get("todos")),
        }
    if isinstance(data.get("meeting_minute"), dict):
        minute_obj = data["meeting_minute"]
    elif isinstance(data.get("minutes"), dict):
        minute_obj = data["minutes"]
    else:
        minute_obj = {}
    minute = minute_obj.get("minute") if isinstance(minute_obj.get("minute"), str) else ""
    todos = tmeet_todo_items(minute_obj.get("todos"))
    if not todos:
        todos = tmeet_todo_items(data.get("todos"))
    return {"action": action, "record_file_id": record_file_id, "minute": minute, "todos": todos}


def tmeet_paragraph_view(parsed: dict[str, Any], *, action: str, record_file_id: str) -> dict[str, Any]:
    data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
    minutes = data.get("minutes") if isinstance(data.get("minutes"), dict) else {}
    paragraphs = minutes.get("paragraphs") if isinstance(minutes.get("paragraphs"), list) else None
    if paragraphs is None:
        paragraphs = data.get("paragraphs") if isinstance(data.get("paragraphs"), list) else []
    cleaned = tmeet_strip_avatar(paragraphs)
    more_raw = data.get("more") if "more" in data else minutes.get("more")
    more = bool(more_raw)
    next_pid: str | None = None
    if more and isinstance(cleaned, list) and cleaned:
        numeric = [
            int(str(item.get("pid")))
            for item in cleaned
            if isinstance(item, dict) and str(item.get("pid") or "").isdigit()
        ]
        if numeric:
            next_pid = str(max(numeric) + 1)
    return {
        "action": action,
        "record_file_id": record_file_id,
        "more": more,
        "next_pid": next_pid,
        "paragraphs": cleaned,
    }


def tmeet_allowed_keys(operation: str, action: str | None) -> set[str]:
    allowed = {"route", "operation", "timeout"}
    if operation == "record_search":
        allowed |= {"start", "end", "query", "limit"}
    elif operation == "record_content":
        allowed |= {"record_file_id", "action"}
        if action in ("minutes", "todos"):
            allowed.add("lang")
        elif action == "transcript":
            allowed |= {"pid", "limit"}
    return allowed


def tmeet_reject_extras(operation: str, arguments: Mapping[str, Any]) -> dict[str, Any] | None:
    """Reject any non-null argument outside the allowed key whitelist for `(operation, action)`."""
    action = arguments.get("action")
    action_text = action.strip() if isinstance(action, str) else None
    allowed = tmeet_allowed_keys(operation, action_text)
    unknown = sorted(
        key for key, value in arguments.items() if value is not None and key not in allowed
    )
    if not unknown:
        return None
    hint = f"本操作不接受参数 {unknown}。请只传该 operation 允许的字段。"
    return tmeet_param_error(hint, error_code="unknown_parameters", error=hint)


def tmeet_parse_auth_status(stdout_text: str, stderr_text: str) -> dict[str, Any]:
    """Parse `tmeet auth status` output identically for legacy bridge and host connector.

    Checks `not_logged_in` first, then `unknown command` BEFORE matching `logged_in`,
    so a CLI contract error that also mentions login words is rejected as `cli_contract_changed`.
    """
    combined = f"{stdout_text}\n{stderr_text}"
    if TMEET_NOT_LOGGED_RE.search(combined):
        return tmeet_failure("not_logged_in", "not_logged_in", TMEET_HINT_LOGIN, "权限或额度")
    if "unknown command" in combined.lower():
        return tmeet_failure(
            "cli_contract_changed",
            "cli_contract_changed",
            TMEET_HINT_CONTRACT,
            "上游不可用",
        )
    if TMEET_LOGGED_IN_RE.search(combined):
        return {
            "ok": True,
            "status": "ok",
            "data": {
                "logged_in": True,
                "refresh_token_days_left": tmeet_refresh_days(combined),
            },
        }
    return tmeet_failure(
        "cli_contract_changed",
        "cli_contract_changed",
        TMEET_HINT_CONTRACT,
        "上游不可用",
    )


def tmeet_file_id(value: Any) -> str:
    if isinstance(value, bool):
        raise ValueError("bad file id")
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise ValueError("bad file id")
    if TMEET_FILE_ID_RE.fullmatch(text) is None:
        raise ValueError("bad file id")
    return text


def tmeet_parse_content_result(
    returncode: int,
    stdout_text: str,
    stderr_text: str,
    *,
    action: str,
    record_file_id: str,
    sanitize_stderr_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Validate and project `tmeet record content` CLI output into canonical bridge/host envelope."""
    parsed = tmeet_parse_json(stdout_text) if returncode == 0 else None
    if not isinstance(parsed, dict) or not tmeet_content_ok(parsed, action):
        failure = (
            tmeet_cli_text_failure(stdout_text, stderr_text, sanitize_stderr_fn=sanitize_stderr_fn)
            if not isinstance(parsed, dict)
            else None
        )
        if failure is not None:
            return failure
        san = sanitize_stderr_fn or _default_sanitize_stderr
        return tmeet_failure(
            "cli_contract_changed",
            "cli_contract_changed",
            TMEET_HINT_CONTRACT,
            "上游不可用",
            stderr=None if isinstance(parsed, dict) else (san(stderr_text) or None),
        )
    if action in ("minutes", "todos"):
        data = tmeet_minutes_view(parsed, action=action, record_file_id=record_file_id)
    else:
        data = tmeet_paragraph_view(parsed, action=action, record_file_id=record_file_id)
    return {"ok": True, "status": "ok", "data": data}


# ---------------------------------------------------------------------------
# 5. `xreach` (`x-timeline`) normalization
# ---------------------------------------------------------------------------

XREACH_CREATED_AT_FMT = "%a %b %d %H:%M:%S %z %Y"
X_QUOTED_ID_KEYS: tuple[str, ...] = (
    "quotedTweetId",
    "quoted_tweet_id",
    "quotedId",
    "quotedStatusId",
    "quoted_status_id",
)
_YMD_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_xreach_created_at_dt(raw: Any) -> datetime | None:
    """Parse xreach `createdAt` (`Wed Oct 21 14:54:03 +0000 2026` or ISO-8601) into a datetime."""
    text = str(raw or "").strip()
    if not text:
        return None
    for fmt in (XREACH_CREATED_AT_FMT, "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        candidate = text[:-1] + "+0000" if fmt.endswith("%z") and text.endswith("Z") else text
        try:
            return datetime.strptime(candidate, fmt)
        except ValueError:
            continue
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        return datetime.fromisoformat(iso)
    except ValueError:
        return None


def parse_xreach_created_at(raw: Any) -> tuple[str, str]:
    """Parse xreach `createdAt` to `(ISO-8601, YYYY-MM-DD)`; falls back to raw text."""
    text = str(raw or "").strip()
    if not text:
        return "", ""
    dt = parse_xreach_created_at_dt(text)
    if dt is not None:
        return dt.isoformat(timespec="seconds"), dt.strftime("%Y-%m-%d")
    return text, text[:10] if _YMD_RE.fullmatch(text[:10]) else ""


def _x_metric_int(val: Any) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def normalize_xreach_item(item: Any) -> dict[str, Any] | None:
    """Map one xreach tweet object to the bridge-normalized `{id, url, author_handle, ...}` shape."""
    if not isinstance(item, dict):
        return None
    tid = str(item.get("id") or "").strip()
    if not tid:
        return None
    user = item.get("user") if isinstance(item.get("user"), dict) else {}
    handle = str(user.get("screenName") or "").strip() or "unknown"
    name = str(user.get("name") or "").strip() or handle
    iso_dt, day = parse_xreach_created_at(item.get("createdAt"))
    quoted_id = ""
    for qk in X_QUOTED_ID_KEYS:
        qv = item.get(qk)
        if qv is not None and str(qv).strip():
            quoted_id = str(qv).strip()
            break
    metrics_raw = item.get("metrics") if isinstance(item.get("metrics"), dict) else {}
    attribution_day = f" ({day}; status {tid})" if day else f" (status {tid})"
    return {
        "id": tid,
        "url": f"https://x.com/{handle}/status/{tid}",
        "author_handle": handle,
        "author_name": name,
        "created_at": iso_dt,
        "text": str(item.get("text") or item.get("full_text") or "").strip(),
        "lang": str(item.get("lang") or "").strip(),
        "metrics": {
            "likes": _x_metric_int(metrics_raw.get("likes", item.get("likeCount"))),
            "reposts": _x_metric_int(metrics_raw.get("reposts", item.get("retweetCount"))),
            "replies": _x_metric_int(metrics_raw.get("replies", item.get("replyCount"))),
            "views": _x_metric_int(metrics_raw.get("views", item.get("viewCount"))),
        },
        "is_reply": bool(item.get("isReply")),
        "is_repost": bool(item.get("isRetweet")),
        "quoted_id": quoted_id or None,
        "source_attribution": f"**X**, @{handle}{attribution_day}",
        "_date": day,
    }


def raw_xreach_utc_dt(raw_item: Any) -> datetime | None:
    if not isinstance(raw_item, dict):
        return None
    dt = parse_xreach_created_at_dt(raw_item.get("createdAt") or raw_item.get("created_at"))
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def pinned_xreach_indices(raw_items: list[Any], *, operation: str) -> set[int]:
    """Identify pinned items excluded from watermark calculations."""
    pinned_keys = ("isPinned", "is_pinned", "pinned")
    has_explicit = any(
        isinstance(item, dict) and any(k in item for k in pinned_keys) for item in raw_items
    )
    if has_explicit:
        return {
            idx
            for idx, item in enumerate(raw_items)
            if isinstance(item, dict) and any(bool(item.get(k)) for k in pinned_keys)
        }
    if operation != "tweets":
        return set()
    timed: list[tuple[int, datetime]] = []
    for idx, raw_item in enumerate(raw_items):
        dt = raw_xreach_utc_dt(raw_item)
        if dt is not None:
            timed.append((idx, dt))
    if len(timed) < 2:
        return set()
    pinned: set[int] = set()
    for pos in range(len(timed) - 1):
        idx_curr, dt_curr = timed[pos]
        _idx_next, dt_next = timed[pos + 1]
        if dt_curr < dt_next:
            pinned.add(idx_curr)
    return pinned


def normalize_x_timeline_output(
    parsed: Any, *, operation: str, count: int, since: str, until: str
) -> dict[str, Any]:
    """Normalize raw xreach JSON into `{items, returned, has_more, truncated, oldest_fetched_at, oldest_returned_at}`."""
    if isinstance(parsed, dict):
        raw_items = parsed.get("items") if isinstance(parsed.get("items"), list) else [parsed]
        has_more = bool(parsed.get("hasMore"))
    elif isinstance(parsed, list):
        raw_items = parsed
        has_more = False
    else:
        raw_items = []
        has_more = False
    pinned_indices = pinned_xreach_indices(raw_items, operation=operation)
    oldest_dt: datetime | None = None
    for idx, raw_item in enumerate(raw_items):
        if idx in pinned_indices:
            continue
        dt_utc = raw_xreach_utc_dt(raw_item)
        if dt_utc is None:
            continue
        if oldest_dt is None or dt_utc < oldest_dt:
            oldest_dt = dt_utc
    oldest_fetched_at = oldest_dt.isoformat(timespec="seconds") if oldest_dt is not None else None
    items: list[dict[str, Any]] = []
    for idx, raw_item in enumerate(raw_items):
        norm = normalize_xreach_item(raw_item)
        if norm is not None:
            if idx in pinned_indices:
                norm["_pinned"] = True
            items.append(norm)
    if operation == "tweets" and (since or until):
        items = [
            it
            for it in items
            if (not since or it["_date"] >= since) and (not until or it["_date"] <= until)
        ]
    truncated = False
    if operation in ("tweets", "search"):
        truncated = len(items) > count
        items = items[:count]
    oldest_ret_dt: datetime | None = None
    for it in items:
        is_pinned = bool(it.pop("_pinned", False))
        it.pop("_date", None)
        if is_pinned:
            continue
        dt_utc = raw_xreach_utc_dt({"createdAt": it.get("created_at")})
        if dt_utc is not None and (oldest_ret_dt is None or dt_utc < oldest_ret_dt):
            oldest_ret_dt = dt_utc
    oldest_returned_at = (
        oldest_ret_dt.isoformat(timespec="seconds") if oldest_ret_dt is not None else None
    )
    return {
        "items": items,
        "returned": len(items),
        "has_more": has_more or truncated,
        "truncated": truncated,
        "oldest_fetched_at": oldest_fetched_at,
        "oldest_returned_at": oldest_returned_at,
    }


# ---------------------------------------------------------------------------
# 6. `last30days` `plan` validation & CLI argument construction
# ---------------------------------------------------------------------------

LAST30DAYS_FORBIDDEN_QUERY_COMMANDS: frozenset[str] = frozenset(
    {
        "setup",
        "self-test",
        "doctor",
        "diagnose",
        "preflight",
        "welcome",
        "install",
        "upgrade",
        "update",
        "init",
        "config",
        "configure",
        "auth",
        "login",
        "store-key",
        "resolve-save-dir",
        "discover",
        "drill",
        "verify-freshness",
        "library",
        "library feed",
        "library search",
        "queue",
        "queue list",
        "queue cover",
    }
)

LAST30DAYS_FORBIDDEN_QUERY_PREFIXES: tuple[str, ...] = (
    "setup ",
    "self-test ",
    "doctor ",
    "diagnose ",
    "preflight ",
    "welcome ",
    "install ",
    "upgrade ",
    "library feed ",
    "library search ",
    "queue list ",
    "queue cover ",
)


def validate_last30days_plan(plan: Any) -> dict[str, Any]:
    """Validate optional `last30days` `plan` JSON object (max 10 subqueries, <= 32 KiB)."""
    if not isinstance(plan, dict) or not plan:
        raise ValueError("plan must be a non-empty JSON object")
    subqueries = plan.get("subqueries")
    if not isinstance(subqueries, list) or not subqueries or len(subqueries) > 10:
        raise ValueError("plan.subqueries must be a non-empty list (max 10 items)")
    for idx, sq in enumerate(subqueries):
        if not isinstance(sq, dict):
            raise ValueError(f"plan.subqueries[{idx}] must be an object")
        s_q = sq.get("search_query")
        r_q = sq.get("ranking_query")
        if not isinstance(s_q, str) or not s_q.strip() or len(s_q.strip()) > 300:
            raise ValueError(f"plan.subqueries[{idx}].search_query must be a non-empty string (<=300 chars)")
        if not isinstance(r_q, str) or not r_q.strip() or len(r_q.strip()) > 300:
            raise ValueError(f"plan.subqueries[{idx}].ranking_query must be a non-empty string (<=300 chars)")
    encoded = json.dumps(plan, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > 32768:
        raise ValueError("plan exceeds 32 KiB limit")
    return plan


def is_within_openclaw_tree(target_dir: Path, ocw_root: Path) -> bool:
    """Return True if resolved `target_dir` falls anywhere under `~/.openclaw` or `ocw_root`."""
    real_target = target_dir.expanduser().resolve()
    forbidden_roots: set[Path] = {
        Path("~/.openclaw").expanduser().resolve(),
        ocw_root.expanduser().resolve(),
    }
    resolved_ocw = ocw_root.expanduser().resolve()
    if resolved_ocw.name == "workspace" and resolved_ocw.parent != resolved_ocw:
        forbidden_roots.add(resolved_ocw.parent)
    for anc in (resolved_ocw, *resolved_ocw.parents):
        if anc.name == ".openclaw":
            forbidden_roots.add(anc)
    for root in forbidden_roots:
        if real_target == root or root in real_target.parents:
            return True
    return False


def _validate_clean_text_shared(val: Any, *, field_name: str, max_len: int) -> str:
    if not isinstance(val, str):
        raise ValueError(f"{field_name} is required and must be a string")
    cleaned = val.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be non-empty")
    if len(cleaned) > max_len:
        raise ValueError(f"{field_name} exceeds max length {max_len}")
    if cleaned.startswith("-") or any(ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"{field_name} contains disallowed characters or leading dash")
    return cleaned


def _validate_int_range_shared(
    val: Any, *, field_name: str, min_val: int, max_val: int, default: int
) -> int:
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{field_name} must be an integer")
    if val < min_val or val > max_val:
        raise ValueError(f"{field_name} must be between {min_val} and {max_val}")
    return val


def build_last30days_cmd(
    clean_args: Mapping[str, Any],
    *,
    python_bin: str,
    script_path: Path,
    cache_dir: Path,
    plan_file: Path | None = None,
) -> list[str]:
    """Validate `last30days` arguments (including optional `plan`) and construct CLI argv."""
    allowed_keys = {"route", "operation", "query", "days", "quick", "plan"}
    extra = set(clean_args.keys()) - allowed_keys
    if extra:
        raise ValueError(
            f"Unsupported parameters for last30days: {sorted(extra)}. Accepted parameters: {sorted(allowed_keys)}"
        )
    raw_op = clean_args.get("operation")
    if raw_op is not None:
        if not isinstance(raw_op, str) or raw_op.strip() not in ("", "search"):
            raise ValueError(
                f"last30days operation must be 'search' or omitted. Accepted parameters: {sorted(allowed_keys)}"
            )
    query = _validate_clean_text_shared(
        clean_args.get("query"), field_name="query", max_len=300
    )
    norm_query = " ".join(query.lower().split())
    if (
        norm_query in LAST30DAYS_FORBIDDEN_QUERY_COMMANDS
        or norm_query.startswith(LAST30DAYS_FORBIDDEN_QUERY_PREFIXES)
    ):
        raise ValueError(f"Maintenance command '{query}' is not allowed for last30days")
    days = _validate_int_range_shared(
        clean_args.get("days"),
        field_name="days",
        min_val=1,
        max_val=30,
        default=30,
    )
    quick = clean_args.get("quick")
    if quick is not None and not isinstance(quick, bool):
        raise ValueError("quick must be a boolean")
    cmd = [
        str(python_bin),
        str(script_path),
        query,
        "--days",
        str(days),
    ]
    if quick is True:
        cmd.append("--quick")
    if plan_file is not None:
        cmd.extend(["--plan", str(plan_file.resolve())])
    save_dir = Path(cache_dir) / "last30days-memory"
    save_dir.mkdir(parents=True, exist_ok=True)
    cmd.extend(["--save-dir", str(save_dir)])
    cmd.append("--emit=json")
    return cmd


# ---------------------------------------------------------------------------
# 7. Financial connectors (`cn-hk`, `estimates`) error text sanitization
# ---------------------------------------------------------------------------

_FIN_DIAGNOSTIC_KEYS: frozenset[str] = frozenset(
    {
        "error",
        "errors",
        "page_error",
        "page_errors",
        "stderr",
        "traceback",
        "exception",
        "cause",
        "detail",
        "details",
        "reason",
        "raw_error",
        "warning",
        "warnings",
        "hint",
        "hints",
        "error_message",
        "failure_reason",
        "status_detail",
        "attempts",
    }
)

_FIN_SECRET_KEY_RE = re.compile(
    r"(?i)(?:api[_-]?key|apikey|token(?!s)|secret|password|passwd|cookie|authorization|(?<![a-z])auth(?![a-z])|credential|proxy)"
)
_FIN_SUMMARY_SECRET_RE = re.compile(
    r"(?i)(?:(?:bearer|basic)\s+[a-z0-9._~+/=-]{4,}|authorization\s*[:=]\s*[^\s,;）|]+|https?://[^\s/@]+:[^\s/@]+@|(?:api[_-]?key|token|secret|password)\s*[:=]\s*[^\s,;）|]+)"
)


def _sanitize_degraded_summary(text: str, *, route: str) -> str:
    """Ensure degraded summaries never carry raw exception/credential strings."""
    cleaned = str(text or "")
    if not cleaned:
        return cleaned
    if _FIN_SUMMARY_SECRET_RE.search(cleaned):
        code, _st = classify_financial_error(cleaned, default_code=f"{route}_upstream_error")
        if "｜" in cleaned:
            prefix, tail = cleaned.split("｜", 1)
            safe_tail = _FIN_SUMMARY_SECRET_RE.sub("[REDACTED]", tail)
            return f"⚠️ 命中的 intent 全部取数失败（{code}），请检查数据源可用性或改用明确指标查询｜{safe_tail}"
        return f"⚠️ 命中的 intent 全部取数失败（{code}），请检查数据源可用性或改用明确指标查询"
    return cleaned


def classify_financial_error(raw_text: Any, *, default_code: str = "upstream_error") -> tuple[str, str]:
    """Map raw exception / upstream diagnostic text to `(fixed_error_code, safe_status)` without leaking text."""
    text = str(raw_text or "").lower()
    if any(tok in text for tok in ("timeout", "timed out", "deadline")):
        return "upstream_timeout", "timeout"
    if any(tok in text for tok in ("429", "rate limit", "too many requests", "quota")):
        return "upstream_rate_limited", "rate_limited"
    if any(tok in text for tok in ("401", "403", "unauthorized", "forbidden", "proxyauthentication", "auth")):
        return "upstream_auth_error", "upstream_error"
    if any(tok in text for tok in ("404", "not found", "no data")):
        return "upstream_not_found", "not_found"
    if any(tok in text for tok in ("proxy", "connection", "ssl", "dns", "refused", "reset", "network", "http")):
        return "upstream_network_error", "upstream_error"
    return default_code, "error"


def _sanitize_financial_node(node: Any, *, route: str, in_error_context: bool = False) -> Any:
    """Recursively preserve business data while replacing raw diagnostic error text with fixed codes."""
    if isinstance(node, dict):
        # Single-field section error dict like `{"error": "HTTPSConnectionPool(...): Bearer SECRET"}`
        # (produced by `consensus_estimates.py:76-108` on partial section failures).
        if set(node.keys()) <= {"error", "hint", "detail", "reason", "traceback", "stderr", "code", "error_code"} and (
            "error" in node or "detail" in node or "reason" in node
        ):
            raw_err = node.get("error") or node.get("detail") or node.get("reason") or ""
            code, _st = classify_financial_error(raw_err, default_code=f"{route}_section_error")
            return {
                "error_code": code,
                "error": f"{route} section unavailable ({code})",
            }

        out: dict[str, Any] = {}
        for k, v in node.items():
            k_str = str(k)
            k_low = k_str.lower()
            if _FIN_SECRET_KEY_RE.search(k_str):
                out[k_str] = "[REDACTED]"
                continue
            if k_low in _FIN_DIAGNOSTIC_KEYS or k_low.endswith(
                ("_error", "_errors", "_warning", "_warnings", "_traceback", "_stderr")
            ):
                if v is None or v == "" or v == [] or v == {}:
                    out[k_str] = v
                elif isinstance(v, str):
                    code, _st = classify_financial_error(v, default_code=f"{route}_upstream_error")
                    out[k_str] = code
                elif isinstance(v, list):
                    sanitized_list: list[Any] = []
                    for item in v:
                        if isinstance(item, dict):
                            sanitized_list.append(
                                _sanitize_financial_node(item, route=route, in_error_context=True)
                            )
                        else:
                            code, _st = classify_financial_error(item, default_code=f"{route}_upstream_error")
                            sanitized_list.append(code)
                    out[k_str] = sanitized_list
                elif isinstance(v, dict):
                    out[k_str] = _sanitize_financial_node(v, route=route, in_error_context=True)
                else:
                    code, _st = classify_financial_error(v, default_code=f"{route}_upstream_error")
                    out[k_str] = code
                continue
            if in_error_context and isinstance(v, str):
                code, _st = classify_financial_error(v, default_code=f"{route}_upstream_error")
                out[k_str] = code
                continue
            if k_low == "summary" and isinstance(v, str):
                out[k_str] = _sanitize_degraded_summary(v, route=route)
                continue
            out[k_str] = _sanitize_financial_node(v, route=route, in_error_context=in_error_context)
        return out
    if isinstance(node, list):
        return [_sanitize_financial_node(item, route=route, in_error_context=in_error_context) for item in node]
    return node


def sanitize_financial_payload(
    payload: Any,
    *,
    route: str,
    operation: str = "",
) -> dict[str, Any]:
    """Filter all nested diagnostic/error texts from a financial script JSON dict while preserving business data."""
    del operation
    if not isinstance(payload, dict):
        return {}
    clean_route = str(route or "finance").strip().replace("-", "_") or "finance"
    sanitized = _sanitize_financial_node(payload, route=clean_route)
    return sanitized if isinstance(sanitized, dict) else {}


def normalize_financial_script_output(
    rc: int,
    out_b: bytes | str,
    *,
    route: str,
    operation: str = "",
    ticker: str = "",
) -> dict[str, Any]:
    """Parse and sanitize `cn-hk` / `estimates` script JSON output identically for legacy bridge and host connectors."""
    text = out_b.decode("utf-8", errors="replace") if isinstance(out_b, bytes) else str(out_b or "")
    try:
        raw_payload = json.loads(text)
    except ValueError:
        return {
            "ok": False,
            "status": "invalid_output",
            "error_code": "invalid_output",
            "exit_code": rc,
            "error": f"{route} script returned invalid JSON",
        }
    if not isinstance(raw_payload, dict):
        return {
            "ok": False,
            "status": "invalid_output",
            "error_code": "invalid_output",
            "error": f"{route} script JSON is not an object",
        }

    sanitized_payload = sanitize_financial_payload(raw_payload, route=route, operation=operation)
    if rc != 0 or raw_payload.get("ok") is False:
        raw_err = raw_payload.get("error") or raw_payload.get("message") or raw_payload.get("detail") or ""
        err_code, safe_status = classify_financial_error(
            raw_err,
            default_code=f"{route.replace('-', '_')}_upstream_error",
        )
        raw_status = str(raw_payload.get("status") or "").strip().lower()
        if raw_status in ("timeout", "rate_limited", "not_found", "invalid_arguments", "upstream_error", "error"):
            safe_status = raw_status
        fail_out: dict[str, Any] = {
            "ok": False,
            "status": safe_status,
            "error_code": err_code,
            "error": f"{route} upstream failed ({err_code})",
            "data": sanitized_payload,
            "exit_code": rc,
        }
        if ticker:
            fail_out["ticker"] = ticker
        return fail_out

    status = str(sanitized_payload.get("status") or "ok")
    out: dict[str, Any] = {
        "ok": True,
        "status": status,
        "data": sanitized_payload,
    }
    if ticker:
        out["ticker"] = ticker
    if route == "cn-hk":
        if isinstance(sanitized_payload.get("rows"), list):
            out["rows"] = sanitized_payload["rows"]
        if "pagination_complete" in sanitized_payload:
            if status == "ok" and (
                sanitized_payload.get("pagination_complete") is False
                or sanitized_payload.get("has_more") is True
                or sanitized_payload.get("truncated") is True
            ):
                out["status"] = "partial"
            for key in (
                "pagination_complete",
                "has_more",
                "truncated",
                "next_page",
                "start_page",
                "last_page",
                "pages_fetched",
                "max_pages",
                "page_size",
                "total_count",
                "page_error",
                "deadline_reached",
            ):
                if key in sanitized_payload:
                    out[key] = sanitized_payload[key]
    return out


# ---------------------------------------------------------------------------
# 8. Company name & alias resolution (AlphaEngine `transcript` title matching)
# ---------------------------------------------------------------------------

_HK_TICKER_NORM_RE = re.compile(r"^(?:HK:)?0*(\d{1,5})(?:\.HK)?$", re.IGNORECASE)
_CN_TICKER_NORM_RE = re.compile(r"^(\d{6})(?:\.(?:SH|SZ|SS|BJ))?$", re.IGNORECASE)


def name_variants(name: str) -> list[str]:
    """Strip legal/holding suffixes (`Amazon.com, Inc.` -> `['Amazon.com', 'Amazon']`)."""
    raw = str(name or "").strip()
    if not raw:
        return []
    legal = re.sub(
        r"(?:[,.]?\s+(?:Corporation|Corp|Incorporated|Inc|Ltd|Limited|Co|Company|PLC|S\.?A|N\.?V|AG|SE)\.?)+$",
        "",
        raw,
        flags=re.I,
    ).strip(" ,.")
    core = re.sub(
        r"(?:\.com|\s+(?:Holdings?|Group|Platforms|Technologies|Technology)\b.*)$",
        "",
        legal,
        flags=re.I,
    ).strip()
    return [n for n in dict.fromkeys((legal, core)) if n]


def _ticker_lookup_candidates(ticker: str) -> set[str]:
    raw = str(ticker or "").strip().upper()
    if not raw:
        return set()
    cands = {raw}
    m_hk = _HK_TICKER_NORM_RE.fullmatch(raw)
    if m_hk and (
        raw.endswith(".HK")
        or raw.startswith("HK:")
        or (raw.isdigit() and len(raw) == 5)
    ):
        num = int(m_hk.group(1))
        cands.update({f"{num:04d}.HK", f"{num}.HK", f"{num:05d}", f"HK:{num:04d}", f"HK:{num:05d}"})
    m_cn = _CN_TICKER_NORM_RE.fullmatch(raw)
    if m_cn:
        code = m_cn.group(1)
        cands.update({code, f"{code}.SH", f"{code}.SZ", f"{code}.SS"})
    return cands


def resolve_company_names_and_aliases(
    ticker: str,
    *,
    code_root: Path | str | None = None,
    allow_yfinance: bool = False,
) -> list[str]:
    """Resolve company names & aliases for `ticker` from watchlist aliases, 13F table, stock name cache, and optional yfinance."""
    raw_ticker = str(ticker or "").strip()
    if not raw_ticker:
        return []
    cands = _ticker_lookup_candidates(raw_ticker)
    found: list[str] = []
    seen_upper: set[str] = {raw_ticker.upper()}

    def _add_name(val: str) -> None:
        cleaned = str(val or "").strip()
        if not cleaned:
            return
        if cleaned.upper() not in seen_upper:
            seen_upper.add(cleaned.upper())
            found.append(cleaned)
        for v in name_variants(cleaned):
            if v.upper() not in seen_upper:
                seen_upper.add(v.upper())
                found.append(v)

    # 1. Core watchlist aliases (`alphaengine_search_cache._CORE_WATCHLIST_ALIASES`)
    alias_map: dict[str, tuple[str, ...]] | None = None
    for mod_name in ("scripts.dalton.alphaengine_search_cache", "alphaengine_search_cache"):
        try:
            mod = __import__(mod_name, fromlist=["_CORE_WATCHLIST_ALIASES"])
            raw_map = getattr(mod, "_CORE_WATCHLIST_ALIASES", None)
            if isinstance(raw_map, dict):
                alias_map = raw_map
                break
        except Exception:
            continue
    if isinstance(alias_map, dict):
        for canon, aliases in alias_map.items():
            canon_u = str(canon or "").strip().upper()
            alias_uppers = {str(a or "").strip().upper() for a in (aliases or ())}
            if canon_u in cands or (alias_uppers & cands):
                for a in (aliases or ()):
                    _add_name(str(a))

    # 2. Local offline tables under `code_root`
    eff_root = Path(code_root).expanduser().resolve() if code_root is not None else Path(__file__).resolve().parent
    t13f = eff_root / "skills" / "13f-tracker" / "scripts" / "name_to_ticker.json"
    if t13f.is_file():
        try:
            table = json.loads(t13f.read_text(encoding="utf-8"))
            if isinstance(table, dict):
                hits = [str(k) for k, v in table.items() if str(v or "").strip().upper() in cands]
                if hits:
                    _add_name(min(hits, key=len).title())
        except (OSError, ValueError):
            pass
    stock_cache = eff_root / "skills" / "cn-hk-findata" / "scripts" / "stock_name_cache.json"
    if stock_cache.is_file():
        try:
            s_table = json.loads(stock_cache.read_text(encoding="utf-8"))
            if isinstance(s_table, dict):
                for k, v in s_table.items():
                    if str(v or "").strip().upper() in cands:
                        _add_name(str(k))
        except (OSError, ValueError):
            pass

    # 3. Optional yfinance fallback when offline tables have no hit
    if not found and allow_yfinance:
        from concurrent.futures import ThreadPoolExecutor

        def _yf_lookup() -> str | None:
            import yfinance as yf  # type: ignore[import-untyped]

            info = yf.Ticker(raw_ticker).get_info()
            return info.get("longName") or info.get("shortName")

        pool = ThreadPoolExecutor(max_workers=1)
        try:
            yf_name = pool.submit(_yf_lookup).result(timeout=12)
            if isinstance(yf_name, str) and yf_name.strip():
                _add_name(yf_name)
        except Exception:
            pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    return found


TRANSCRIPT_NO_MATCH_HINT: str = (
    "业绩会转写仅来自 AlphaEngine（单次最多扫描 10 页 × 50 条）；若 coverage.complete=false 且带 coverage.continuation_params，"
    "表示本次有界检索未扫完全量，请把 continuation_params 交给 research(route='alphaengine', operation='search_library', ...) 继续翻页；"
    "若 complete=true 确定无匹配，请换公司名（中英文用 | 分隔，如 query='腾讯|Tencent'）重试，或者扩大 start/end 时间范围。"
)
TRANSCRIPT_READ_WITH: str = (
    'research(route="alphaengine", operation="get_document", params={"doc_id": "<doc_id>"})'
)
TRANSCRIPT_NOTE: str = (
    "ASR 稿，引用时标注转写误差，截掉末尾重复段；broker_callback 是券商回访，不是公司电话会。全文额度有限，只读需要的期次。"
)


def _default_yfinance_company_name(ticker: str, *, timeout_s: float = 12.0) -> str | None:
    """Resolve `ticker` via yfinance (12s ceiling) matching legacy `data_gateway._ticker_company_name`."""
    from concurrent.futures import ThreadPoolExecutor

    def _lookup() -> str | None:
        import yfinance as yf  # type: ignore[import-untyped]

        info = yf.Ticker(ticker).get_info()
        if isinstance(info, Mapping):
            val = info.get("longName") or info.get("shortName")
            return str(val).strip() if isinstance(val, str) and val.strip() else None
        return None

    pool = ThreadPoolExecutor(max_workers=1)
    try:
        name = pool.submit(_lookup).result(timeout=timeout_s)
        return name if name else None
    except Exception:
        return None
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def ticker_company_name(
    ticker: str,
    *,
    code_root: Path | str | None = None,
    yf_lookup_fn: Callable[[str], str | None] | None = None,
) -> str | None:
    """Canonical legacy `ticker -> company name` resolution: yfinance first (12s cap), then 13F table."""
    raw_ticker = str(ticker or "").strip()
    if not raw_ticker:
        return None
    lookup_fn = yf_lookup_fn or _default_yfinance_company_name
    try:
        name = lookup_fn(raw_ticker)
        if isinstance(name, str) and name.strip():
            return name.strip()
    except Exception:
        pass
    eff_root = (
        Path(code_root).expanduser().resolve()
        if code_root is not None
        else Path(__file__).resolve().parent
    )
    t13f = eff_root / "skills" / "13f-tracker" / "scripts" / "name_to_ticker.json"
    try:
        table = json.loads(t13f.read_text(encoding="utf-8"))
        if isinstance(table, dict):
            target = raw_ticker.upper()
            hits = [str(k) for k, v in table.items() if str(v or "").strip().upper() == target]
            return min(hits, key=len).title() if hits else None
    except (OSError, ValueError):
        pass
    return None


def resolve_transcript_names_and_query(
    ticker: str,
    raw_query: str = "",
    *,
    code_root: Path | str | None = None,
    company_name_resolver: Callable[[str], str | None] | None = None,
) -> tuple[list[str], str]:
    """Resolve transcript title-match `names` and default AlphaEngine `search_query` identically to legacy.

    Preserves exact legacy order: `[ticker] + query_names + name_variants(resolved)` with
    `resolved` coming from yfinance-first `ticker_company_name`, and `search_query = " ".join(query_names) or names[-1]`.
    """
    clean_ticker = str(ticker or "").strip()
    query_names = [n.strip() for n in re.split(r"[|,，/]", str(raw_query or "")) if n.strip()]
    names: list[str] = [clean_ticker] + query_names
    resolved = (
        company_name_resolver(clean_ticker)
        if callable(company_name_resolver)
        else ticker_company_name(clean_ticker, code_root=code_root)
    )
    if isinstance(resolved, str) and resolved.strip():
        seen_upper = {x.upper() for x in names}
        variants = name_variants(resolved) or [resolved.strip()]
        for variant in variants:
            if variant.upper() not in seen_upper:
                seen_upper.add(variant.upper())
                names.append(variant)
    search_query = " ".join(query_names) or names[-1]
    return names, search_query


def classify_transcript_payload(
    payload: dict[str, Any],
    *,
    coverage: dict[str, Any] | None,
    candidates: list[Any],
    stale_cursor_reason: str | None = None,
    stale_cursor_note: str = "",
) -> dict[str, Any]:
    """Apply canonical legacy transcript coverage / empty classification in place and return `payload`.

    Key invariant: when `coverage.complete is False` (bounded pagination scan did NOT finish),
    NEVER mark the response as `empty` / `no_matching_transcripts` — always return `ok=True`,
    `status="partial"` with `coverage` (including `continuation_params`) and continuation guidance.
    """
    if isinstance(coverage, dict) and coverage.get("complete") is False:
        raw_records_sc = coverage.get("records_scanned")
        records_sc = (
            raw_records_sc
            if isinstance(raw_records_sc, int) and not isinstance(raw_records_sc, bool)
            else None
        )
        raw_pages_sc = coverage.get("pages_scanned")
        pages_sc = (
            raw_pages_sc
            if isinstance(raw_pages_sc, int) and not isinstance(raw_pages_sc, bool)
            else None
        )
        payload["ok"] = True
        payload["status"] = "partial"
        payload.pop("empty_reason", None)
        payload["coverage"] = coverage
        if isinstance(coverage.get("warnings"), list) and coverage["warnings"]:
            payload.setdefault("warnings", list(coverage["warnings"]))
        if len(candidates) > 0:
            if isinstance(payload.get("data"), dict):
                payload["data"]["ok"] = True
                payload["data"]["coverage"] = coverage
            scan_clause = f"（扫描了 {records_sc} 条）" if records_sc is not None else ""
            if stale_cursor_reason or not coverage.get("continuation_params"):
                payload["hint"] = (
                    f"已找到 {len(candidates)} 篇候选，但检索未覆盖完整期间{scan_clause}，最新一场可能不在其中；"
                    + stale_cursor_note
                )
            else:
                payload["hint"] = (
                    f"已找到 {len(candidates)} 篇候选，但检索未覆盖完整期间{scan_clause}，最新一场可能不在其中；"
                    "可用 continuation 参数续查（请将 coverage.continuation_params 交给 research(route='alphaengine', operation='search_library', ...)，不要传回 transcript）。"
                )
        else:
            payload.pop("fallback", None)
            if isinstance(payload.get("data"), dict):
                payload["data"]["ok"] = True
                payload["data"].pop("fallback", None)
                payload["data"].setdefault("transcripts", [])
                payload["data"]["coverage"] = coverage
            if pages_sc is not None and records_sc is not None:
                scan_desc = f"AlphaEngine 已扫描前 {pages_sc} 页 / {records_sc} 条，coverage.complete=false，"
            elif records_sc is not None:
                scan_desc = f"AlphaEngine 已扫描 {records_sc} 条，coverage.complete=false，"
            elif pages_sc is not None:
                scan_desc = f"AlphaEngine 已扫描前 {pages_sc} 页，coverage.complete=false，"
            else:
                scan_desc = "coverage.complete=false，"
            if stale_cursor_reason or not coverage.get("continuation_params"):
                payload["hint"] = (
                    f"本次有界检索未命中（{scan_desc}尚未扫完全量，不能据此判为无匹配）；"
                    + stale_cursor_note
                )
            else:
                payload["hint"] = (
                    f"本次有界检索未命中（{scan_desc}尚未扫完全量，不能据此判为无匹配）；"
                    "请将 coverage.continuation_params 交给 research(route='alphaengine', operation='search_library', ...) 继续翻页检索（不要传回 transcript），"
                    "或缩小 start/end 窗口、用 | 分隔中英文公司名重试。"
                )
        return payload

    if len(candidates) == 0:
        payload["ok"] = True
        if str(payload.get("status") or "").strip().lower() in ("error", "no_match", "", "partial"):
            payload["status"] = "empty"
        payload.pop("fallback", None)
        payload["empty_reason"] = str(payload.get("empty_reason") or "no_matching_transcripts")
        payload.setdefault("results", [])
        if isinstance(payload.get("data"), dict):
            payload["data"]["ok"] = True
            payload["data"].pop("fallback", None)
            payload["data"].setdefault("transcripts", [])
        payload["hint"] = TRANSCRIPT_NO_MATCH_HINT
        return payload

    payload["ok"] = True
    payload["status"] = "ok"
    return payload


# ---------------------------------------------------------------------------
# 9. AlphaEngine usage JSONL entry builder (aligned with `alphaengine_usage_report.py`)
# ---------------------------------------------------------------------------


def normalize_alphaengine_doc_id(raw: Any) -> str:
    text = str(raw or "").strip()
    if text.lower().startswith("alphaengine:"):
        text = text.split(":", 1)[1].strip()
    return text


def alphaengine_usage_op(operation: str) -> str:
    op_clean = str(operation or "").strip()
    return {
        "search_library": "search",
        "transcript": "search",
        "list_filters": "search",
        "list_recording_tasks": "search",
        "get_document_info": "meta",
        "list_attachments": "meta",
        "get_recording_status": "meta",
        "get_recording_task": "meta",
        "get_document": "read",
        "book_institution_meeting": "write",
        "auth_status": "status",
    }.get(op_clean, op_clean or "call")


def _parse_int_param_shared(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return None


def _unwrap_alphaengine_sc(inner: Mapping[str, Any]) -> Mapping[str, Any]:
    """Unwrap `structuredContent` or JSON-encoded `content[0].text` matching `source_identity._unwrap_mcp_proxy_payload`."""
    sc = inner.get("structuredContent")
    if isinstance(sc, Mapping):
        return sc
    content = inner.get("content")
    if isinstance(content, list) and content:
        first = content[0]
        if isinstance(first, Mapping) and isinstance(first.get("text"), str):
            try:
                parsed = json.loads(first["text"])
                if isinstance(parsed, Mapping):
                    return parsed
            except (TypeError, ValueError):
                pass
    return inner


def extract_transcript_candidates(payload: Mapping[str, Any] | None) -> list[Any]:
    """Extract the candidate list from a `transcript` payload (`transcripts` / `results` / `items`)."""
    if not isinstance(payload, Mapping):
        return []
    data_val = payload.get("data")
    if isinstance(data_val, Mapping):
        for k in ("transcripts", "results", "items"):
            v = data_val.get(k)
            if isinstance(v, list):
                return v
    for k in ("transcripts", "results", "items"):
        v = payload.get(k)
        if isinstance(v, list):
            return v
    if isinstance(data_val, Mapping):
        sc_t = _unwrap_alphaengine_sc(data_val)
        for k in ("transcripts", "results", "items"):
            v = sc_t.get(k)
            if isinstance(v, list):
                return v
    return []


def build_transcript_coverage(
    *,
    pages_scanned: int,
    pages_succeeded: int,
    records_scanned: int,
    last_ok: bool,
    warnings: list[str],
    page_errors: list[dict[str, Any]],
    query: str,
    date_from: str,
    date_to: str,
    cursor: str | None,
    last_page_cursor: str | None,
    type_id: str = "IND_SECOND_5FA442AE",
    limit: int = 50,
    base_continuation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build canonical `transcript` `coverage` dict (shared by legacy `data_gateway.py` and host `alphaengine.py`).

    Distinguishes first-page failure (`pages_succeeded == 0`) from subsequent-page scan interruption
    (`pages_succeeded > 0` and `not last_ok`), always preserving `page_errors` and a retryable
    `continuation_params` (with cursor) when a subsequent page fails — even if earlier pages had 0 items.
    """
    eff_warnings = list(warnings)
    if not last_ok and pages_succeeded > 0 and not eff_warnings:
        eff_warnings.append("后续检索页失败，当前结果不完整")
    complete = (not eff_warnings) and bool(last_ok)
    coverage: dict[str, Any] = {
        "pages_scanned": int(pages_scanned),
        "records_scanned": int(records_scanned),
        "complete": complete,
        "warnings": eff_warnings,
    }
    if page_errors:
        coverage["page_errors"] = list(page_errors)
    cont_cursor = last_page_cursor if (last_ok and last_page_cursor) else cursor
    if not complete and (eff_warnings or (pages_succeeded > 0 and cont_cursor)):
        cont: dict[str, Any] = (
            dict(base_continuation)
            if isinstance(base_continuation, Mapping)
            else {"type_ids": [type_id], "include_snippets": False}
        )
        cont.update(
            {
                "query": query,
                "date_from": date_from,
                "date_to": date_to,
                "sort": "relevance",
                "limit": int(limit),
            }
        )
        if cont_cursor:
            cont["cursor"] = cont_cursor
        elif "cursor" in cont and not cont["cursor"]:
            cont.pop("cursor", None)
        coverage["continuation_params"] = cont
    return coverage


def extract_alphaengine_usage_count(operation: str, payload: Mapping[str, Any] | None) -> int:
    """Canonical usage `count` extractor shared by both legacy bridge and host AlphaEngine connector."""
    if not isinstance(payload, Mapping) or not bool(payload.get("ok")):
        return 0
    op_clean = str(operation or "search_library").strip()
    inner = payload.get("data") if isinstance(payload.get("data"), Mapping) else payload
    if op_clean == "transcript":
        return len(extract_transcript_candidates(payload))
    sc: Mapping[str, Any] = _unwrap_alphaengine_sc(inner) if isinstance(inner, Mapping) else {}
    if op_clean in ("search_library", "list_recording_tasks", ""):
        ret_val = sc.get("returned")
        if isinstance(ret_val, int) and not isinstance(ret_val, bool):
            return max(0, ret_val)
        if isinstance(sc.get("results"), list):
            return len(sc["results"])
        if isinstance(payload.get("result_count"), int) and not isinstance(payload.get("result_count"), bool):
            return max(0, payload["result_count"])
        if isinstance(payload.get("results"), list):
            return len(payload["results"])
        return 0
    if op_clean == "list_attachments":
        att_cnt = sc.get("attachment_count")
        if isinstance(att_cnt, int) and not isinstance(att_cnt, bool):
            return max(0, att_cnt)
        if isinstance(sc.get("attachments"), list):
            return len(sc["attachments"])
        if isinstance(payload.get("attachments"), list):
            return len(payload["attachments"])
        return 0
    if op_clean == "list_filters":
        ret_val = sc.get("returned")
        if isinstance(ret_val, int) and not isinstance(ret_val, bool):
            return max(0, ret_val)
        top_ret = payload.get("returned")
        if isinstance(top_ret, int) and not isinstance(top_ret, bool):
            return max(0, top_ret)
        for list_key in (
            "categories",
            "document_types",
            "companies",
            "industries",
            "sources",
            "watchlist_groups",
            "stocks",
            "regions",
            "institutions",
            "items",
            "results",
        ):
            if isinstance(sc.get(list_key), list):
                return len(sc[list_key])
            if isinstance(payload.get(list_key), list):
                return len(payload[list_key])
        cnt_val = sc.get("count")
        if isinstance(cnt_val, int) and not isinstance(cnt_val, bool):
            return max(0, cnt_val)
        top_cnt = payload.get("count")
        if isinstance(top_cnt, int) and not isinstance(top_cnt, bool):
            return max(0, top_cnt)
        return 0
    if op_clean in (
        "get_document",
        "get_document_info",
        "get_recording_status",
        "get_recording_task",
        "book_institution_meeting",
        "auth_status",
    ):
        return 1
    return 0


def build_alphaengine_usage_entry(
    *,
    operation: str,
    arguments: Mapping[str, Any] | None,
    ok: bool,
    error_category: str | None = "",
    count: int = 0,
    caller: Mapping[str, str] | None = None,
    cache: str = "",
    upstream: bool = True,
    date_from: str | None = None,
    date_to: str | None = None,
    pages_scanned: int | None = None,
    breaker_tripped: bool = False,
    breaker_open: bool = False,
    first_open: bool | None = None,
    doc_id_override: str | None = None,
) -> dict[str, Any]:
    """Construct the canonical AlphaEngine JSONL usage ledger line consumed by `alphaengine_usage_report.py`."""
    args = arguments if isinstance(arguments, Mapping) else {}
    params = args.get("params") if isinstance(args.get("params"), Mapping) else {}
    query = str(args.get("query") or params.get("query") or "").strip()
    raw_doc_id = (
        str(doc_id_override).strip()
        if doc_id_override is not None and str(doc_id_override).strip()
        else str(params.get("doc_id") or args.get("doc_id") or args.get("document") or "")
    )
    doc_id = normalize_alphaengine_doc_id(raw_doc_id).strip() if raw_doc_id.strip() else ""
    op_raw = str(operation or "").strip()
    op_code = alphaengine_usage_op(op_raw)
    op_category_zh = {
        "search": "检索",
        "meta": "元数据",
        "read": "read",
        "write": "写操作",
        "status": "状态",
    }.get(op_code, op_code)
    eff_date_from = (
        str(date_from).strip()
        if date_from is not None
        else str(
            args.get("start")
            or params.get("date_from")
            or params.get("start_date")
            or params.get("start")
            or ""
        ).strip()
    )
    eff_date_to = (
        str(date_to).strip()
        if date_to is not None
        else str(
            args.get("end")
            or params.get("date_to")
            or params.get("end_date")
            or params.get("end")
            or ""
        ).strip()
    )
    entry: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "op": op_code,
        "operation": op_raw or "search_library",
        "op_category": op_category_zh,
        "query_sha256_12": (
            hashlib.sha256(query.encode("utf-8")).hexdigest()[:12] if query else ""
        ),
        "doc_id": doc_id,
        "count": max(0, int(count)) if isinstance(count, int) and not isinstance(count, bool) else 0,
        "ok": bool(ok),
        "error_category": str(error_category or "").strip(),
        "user": str((caller or {}).get("user") or ""),
        "workspace": str((caller or {}).get("workspace") or ""),
        "thread": str((caller or {}).get("thread") or ""),
        "cache": str(cache or ""),
        "upstream": bool(upstream),
        "date_from": eff_date_from,
        "date_to": eff_date_to,
    }
    if pages_scanned is not None and isinstance(pages_scanned, int) and not isinstance(pages_scanned, bool):
        entry["pages_scanned"] = pages_scanned
    if breaker_tripped:
        entry["breaker_tripped"] = True
    if breaker_open:
        entry["breaker_open"] = True
    if first_open is not None:
        entry["first_open"] = bool(first_open)
    if op_code == "read" or op_raw == "get_document":
        entry["content_field"] = str(params.get("content_field") or "auto").strip()
        off_parsed = _parse_int_param_shared(params.get("offset"))
        entry["offset"] = max(0, int(off_parsed)) if off_parsed is not None else 0
    if params.get("roadshow_id") is not None and str(params.get("roadshow_id")).strip():
        entry["roadshow_id"] = str(params.get("roadshow_id")).strip()
    return entry


# ---------------------------------------------------------------------------
# 10. AlphaEngine upstream business-failure & rate-limit classification
#     (extracted from legacy `researchdata_bridge.py` so host & legacy share 1 impl)
# ---------------------------------------------------------------------------

BUSINESS_NO_MATCH_REASONS: frozenset[str] = frozenset(
    {
        "alphaengine_no_match",
        "no_match",
        "no_results",
        "empty",
        "no_matching_transcripts",
        "no_matching_records",
        "no_matching_items",
    }
)

FAILURE_STATUSES: frozenset[str] = frozenset(
    {
        "error",
        "failed",
        "forbidden",
        "unauthorized",
        "not_authorized",
        "rate_limited",
        "timeout",
        "quota_exceeded",
        "script_error",
        "degraded",
        "canceled",
        "auth_expired",
        "invalid_output",
        "source_missing",
        "invalid_arguments",
        "not_found",
        "partial_error",
        "paid_source_not_allowed",
        "handoff_filtered",
    }
)
GENERIC_FAILURE_STATUSES: frozenset[str] = frozenset({"error", "failed", "partial_error"})
SPECIFIC_FAILURE_STATUSES: frozenset[str] = FAILURE_STATUSES - GENERIC_FAILURE_STATUSES
NON_FAILURE_STATUS_WORDS: frozenset[str] = frozenset(
    {"", "ok", "success", "succeeded", "empty", "no_match", "no-results", "no_results"}
)


def is_business_no_match_reason(reason: Any) -> bool:
    """Return True when `reason` is an explicit business no-match code rather than an error."""
    return str(reason or "").strip().lower() in BUSINESS_NO_MATCH_REASONS


def pick_failure_status(*statuses: str) -> str:
    """Return the most specific failure status across layers."""
    generic_hit = ""
    for raw in statuses:
        st = str(raw or "").strip().lower()
        if not st or st not in FAILURE_STATUSES:
            continue
        if st in SPECIFIC_FAILURE_STATUSES:
            return st
        if not generic_hit:
            generic_hit = st
    return generic_hit


def unwrap_upstream_error_info(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Unwrap nested error details and compute `failed: bool` across top-level, `data`, `data.structuredContent`, `data.content`, and `source_status`."""
    data_obj = payload.get("data")
    data_dict = data_obj if isinstance(data_obj, dict) else {}
    fb_obj = payload.get("fallback") if "fallback" in payload else data_dict.get("fallback")
    fb_dict = fb_obj if isinstance(fb_obj, dict) else {}
    fb_source = str(fb_dict.get("source") or "").strip().lower()
    fb_reason = str(fb_dict.get("reason") or "").strip().lower()
    data_reason = str(data_dict.get("reason") or "").strip().lower()
    raw_top_reason = str(payload.get("reason") or "").strip()
    top_reason = "" if is_business_no_match_reason(raw_top_reason) else raw_top_reason
    top_status = str(payload.get("status") or "").strip()
    d_status = str(data_dict.get("status") or "").strip()
    top_code = str(payload.get("error_code") or "").strip()
    top_err = str(payload.get("error") or "").strip()
    d_err_raw = str(data_dict.get("error") or "").strip()
    ae_err = str(data_dict.get("alphaengine_error") or "").strip()

    is_alphaengine_no_match = (
        "alphaengine_no_match" in (fb_reason, data_reason, raw_top_reason.lower())
        and top_status.lower() not in FAILURE_STATUSES
        and d_status.lower() not in FAILURE_STATUSES
        and not top_err
        and not d_err_raw
        and not ae_err
        and payload.get("isError") is not True
        and data_dict.get("isError") is not True
    )

    is_top_err = (
        (payload.get("ok") is False and not is_alphaengine_no_match)
        or payload.get("isError") is True
        or bool(top_err)
        or top_status.lower() in FAILURE_STATUSES
        or (fb_source == "roic" and not is_alphaengine_no_match)
    )
    if is_top_err and not top_err:
        top_msg = str(payload.get("message") or "").strip()
        if top_msg:
            top_err = top_msg

    unwrapped_err = ""
    status_candidates: list[str] = []
    if top_status.lower() in FAILURE_STATUSES:
        status_candidates.append(top_status)
    unwrapped_code = ""
    is_data_err = False
    is_sc_err = False
    has_content_err = False

    if isinstance(data_obj, dict):
        d_reason = str(data_obj.get("reason") or "").strip()
        is_data_err = (
            is_top_err
            or (data_obj.get("ok") is False and not is_alphaengine_no_match)
            or data_obj.get("isError") is True
            or bool(d_err_raw)
            or bool(ae_err)
            or d_reason.lower() == "alphaengine_error"
            or d_status.lower() in FAILURE_STATUSES
        )
        if ae_err:
            unwrapped_err = ae_err
        d_err = str(
            d_err_raw
            or (data_obj.get("message") if is_data_err else "")
            or ""
        ).strip()
        if d_err and not unwrapped_err:
            unwrapped_err = d_err
        if (
            d_reason
            and d_reason != "alphaengine_error"
            and not is_business_no_match_reason(d_reason)
            and is_data_err
            and not unwrapped_err
        ):
            unwrapped_err = d_reason
        if d_status.lower() in FAILURE_STATUSES:
            status_candidates.append(d_status)
        d_code = str(data_obj.get("error_code") or "").strip()
        if d_code:
            unwrapped_code = d_code

        sc = data_obj.get("structuredContent")
        if isinstance(sc, dict):
            sc_status = str(sc.get("status") or "").strip()
            sc_reason = str(sc.get("reason") or "").strip()
            sc_err_raw = str(sc.get("alphaengine_error") or sc.get("error") or "").strip()
            is_sc_err = (
                sc.get("ok") is False
                or sc.get("isError") is True
                or bool(sc_err_raw)
                or sc_reason.lower() == "alphaengine_error"
                or sc_status.lower() in FAILURE_STATUSES
            )
            sc_err = str(
                sc_err_raw
                or (sc.get("message") if (is_sc_err or is_data_err) else "")
                or (
                    sc_reason
                    if (is_sc_err or is_data_err)
                    and sc_reason != "alphaengine_error"
                    and not is_business_no_match_reason(sc_reason)
                    else ""
                )
                or ""
            ).strip()
            if sc_err and not unwrapped_err:
                unwrapped_err = sc_err
            if sc_status.lower() in FAILURE_STATUSES:
                status_candidates.append(sc_status)
            sc_code = str(sc.get("error_code") or sc.get("code") or "").strip()
            if sc_code and not unwrapped_code:
                unwrapped_code = sc_code

        content_list = data_obj.get("content")
        if isinstance(content_list, list):
            for block in content_list:
                if not isinstance(block, dict):
                    continue
                if block.get("isError") is True:
                    has_content_err = True
                txt = str(block.get("text") or "").strip()
                if not txt:
                    continue
                try:
                    parsed_txt = json.loads(txt)
                except Exception:
                    parsed_txt = None
                if isinstance(parsed_txt, dict):
                    p_status = str(parsed_txt.get("status") or "").strip()
                    p_reason = str(parsed_txt.get("reason") or "").strip()
                    p_err_raw = str(
                        parsed_txt.get("alphaengine_error") or parsed_txt.get("error") or ""
                    ).strip()
                    is_pt_err = (
                        parsed_txt.get("ok") is False
                        or parsed_txt.get("isError") is True
                        or bool(p_err_raw)
                        or p_reason.lower() == "alphaengine_error"
                        or p_status.lower() in FAILURE_STATUSES
                    )
                    if is_pt_err:
                        has_content_err = True
                    p_err = str(
                        p_err_raw
                        or (parsed_txt.get("message") if (is_pt_err or is_data_err) else "")
                        or (
                            p_reason
                            if (is_pt_err or is_data_err)
                            and p_reason != "alphaengine_error"
                            and not is_business_no_match_reason(p_reason)
                            else ""
                        )
                        or ""
                    ).strip()
                    if p_err and not unwrapped_err:
                        unwrapped_err = p_err
                    if p_status.lower() in FAILURE_STATUSES:
                        status_candidates.append(p_status)
                    p_code = str(parsed_txt.get("error_code") or parsed_txt.get("code") or "").strip()
                    if p_code and not unwrapped_code:
                        unwrapped_code = p_code
                elif (
                    block.get("isError") is True
                    or data_obj.get("isError") is True
                    or payload.get("ok") is False
                ) and not unwrapped_err:
                    unwrapped_err = txt

    sub_errors: list[str] = []
    for sub_key in ("alphaengine", "guidepoint"):
        sub_obj = (
            payload.get(sub_key)
            if isinstance(payload.get(sub_key), dict)
            else (data_dict.get(sub_key) if isinstance(data_dict.get(sub_key), dict) else None)
        )
        if isinstance(sub_obj, dict):
            sub_st = str(sub_obj.get("status") or sub_obj.get("state") or "").strip()
            if (
                sub_obj.get("ok") is False
                or sub_obj.get("isError") is True
                or bool(sub_obj.get("error"))
                or sub_st.lower() in FAILURE_STATUSES
            ):
                sub_r = str(
                    sub_obj.get("error") or sub_obj.get("reason") or sub_st or "failed"
                ).strip()
                sub_errors.append(f"{sub_key}: {sub_r}")
                if sub_st.lower() in FAILURE_STATUSES:
                    status_candidates.append(sub_st)

    sc_dict = (
        data_dict.get("structuredContent")
        if isinstance(data_dict.get("structuredContent"), dict)
        else {}
    )
    for src_status in (
        payload.get("source_status"),
        data_dict.get("source_status"),
        sc_dict.get("source_status"),
    ):
        if not isinstance(src_status, dict):
            continue
        for s_name, s_val in src_status.items():
            if any(x.startswith(f"{s_name}:") for x in sub_errors):
                continue
            if isinstance(s_val, dict):
                s_st = str(s_val.get("status") or s_val.get("state") or "").strip()
                if (
                    s_val.get("ok") is False
                    or s_val.get("isError") is True
                    or bool(s_val.get("error"))
                    or s_st.lower() in FAILURE_STATUSES
                ):
                    s_r = str(
                        s_val.get("error") or s_val.get("reason") or s_st or "failed"
                    ).strip()
                    sub_errors.append(f"{s_name}: {s_r}")
                    if s_st.lower() in FAILURE_STATUSES:
                        status_candidates.append(s_st)
            elif isinstance(s_val, str):
                s_st = s_val.strip()
                if s_st.lower() in FAILURE_STATUSES:
                    sub_errors.append(f"{s_name}: {s_st}")
                    status_candidates.append(s_st)

    eff_err = top_err
    if not eff_err or eff_err in ("调用失败", "alphaengine_error", "error", "failed"):
        if unwrapped_err:
            eff_err = unwrapped_err
        elif top_reason and top_reason != "alphaengine_error":
            eff_err = top_reason
        elif sub_errors:
            eff_err = f"部分数据源调用失败 ({'; '.join(sub_errors)})"
        elif top_reason:
            eff_err = top_reason
    elif unwrapped_err and unwrapped_err not in eff_err:
        eff_err = f"{eff_err} ({unwrapped_err})"

    failed = bool(
        is_top_err
        or is_data_err
        or is_sc_err
        or has_content_err
        or sub_errors
        or unwrapped_err
    )
    picked_failure_status = pick_failure_status(*status_candidates)
    if failed:
        keep_top = (
            top_status if top_status.strip().lower() not in NON_FAILURE_STATUS_WORDS else ""
        )
        eff_status = picked_failure_status or keep_top or "error"
    else:
        eff_status = picked_failure_status or top_status
    eff_code = top_code or unwrapped_code
    return {
        "failed": failed,
        "error": eff_err,
        "status": eff_status,
        "error_code": eff_code,
        "combined_text": " ".join(
            filter(None, [top_err, top_reason, unwrapped_err, " ".join(sub_errors)])
        ),
    }


def classify_ae_search_breaker_signal(
    err_cat: str,
    err_probe: Mapping[str, Any],
    parsed: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Return `(should_trip, reason_summary)` strictly for AlphaEngine quota/rate-limit errors."""
    probe_dict = dict(err_probe) if isinstance(err_probe, Mapping) else {}
    parsed_dict = dict(parsed) if isinstance(parsed, Mapping) else {}
    unwrapped = unwrap_upstream_error_info(probe_dict)
    status = str(unwrapped.get("status") or probe_dict.get("status") or "").strip().lower()
    err_code = str(
        unwrapped.get("error_code") or probe_dict.get("error_code") or ""
    ).strip().lower()
    raw_err = str(
        unwrapped.get("error")
        or probe_dict.get("error")
        or probe_dict.get("reason")
        or parsed_dict.get("error_message")
        or ""
    ).strip()
    combined_text = str(unwrapped.get("combined_text") or raw_err).strip()
    combined_lower = combined_text.lower()

    # Explicit parameter errors (including E_BAD_* even when numeric tokens like 403 appear) never trip.
    if (
        err_cat == "参数错误"
        or status == "invalid_arguments"
        or err_code.startswith("e_bad_")
        or "e_bad_" in combined_lower
    ):
        return False, ""

    data_dict = probe_dict.get("data") if isinstance(probe_dict.get("data"), Mapping) else {}
    sc_dict = (
        data_dict.get("structuredContent")
        if isinstance(data_dict.get("structuredContent"), Mapping)
        else {}
    )
    structured_429 = any(
        d.get("status_code") == 429
        for d in (probe_dict, unwrapped, data_dict, sc_dict)
        if isinstance(d, Mapping) and not isinstance(d.get("status_code"), bool)
    )
    is_http_429_text = bool(
        re.search(
            r"(?:\bhttp(?:/[0-9.]+)?\s+429\b|\bstatus(?:_code)?(?:\s*[:=]\s*|\s+)429\b|too many requests)",
            combined_lower,
        )
    )
    is_quota_text = any(
        tok in combined_text
        for tok in (
            "无查看权限或额度已达上限",
            "额度已达上限",
            "额度不足",
            "超出额度",
            "额度已用完",
            "额度用尽",
        )
    )
    is_rate_text = any(
        tok in combined_text
        for tok in ("频率限制", "频率上限", "频率过高", "请求过于频繁", "超出频率")
    ) or bool(re.search(r"\brate[\s_-]?limit(?:ed)?\b|\bquota[\s_-]?exceeded\b", combined_lower))
    is_quota_or_rate = (
        structured_429
        or is_http_429_text
        or status in ("quota_exceeded", "rate_limited")
        or err_code in ("quota_exceeded", "rate_limited")
        or "quota_exceeded" in combined_lower
        or "rate_limited" in combined_lower
        or is_quota_text
        or is_rate_text
    )
    if not is_quota_or_rate:
        return False, ""

    excerpt_src = re.sub(r"^[A-Z][A-Z0-9_]*:\s*", "", raw_err or combined_text).strip()
    excerpt = _log_redaction.clean_log_field(excerpt_src or raw_err or status, max_len=300)[:80]
    cat_label = str(err_cat or "权限或额度").strip()
    reason = f"{cat_label}：{excerpt}" if excerpt else cat_label
    return True, reason


def inspect_alphaengine_upstream_result(
    result_obj: Mapping[str, Any] | None,
    *,
    http_status_code: int | None = None,
    raw_text: str = "",
) -> dict[str, Any]:
    """Evaluate an AlphaEngine MCP `tools/call` result or HTTP error using the legacy bridge rules.

    Detects:
      - HTTP >= 400 status (including HTTP 429 -> `rate_limited` + breaker signal)
      - MCP `isError=True`
      - Structured business failures (`structuredContent.ok=false`, `structuredContent.error`,
        `structuredContent.status` in `FAILURE_STATUSES`, or JSON `content[0].text` failures)
      - Quota / rate-limit classification via `classify_ae_search_breaker_signal`
    """
    if http_status_code is not None and int(http_status_code) >= 400:
        code_int = int(http_status_code)
        body_dict: dict[str, Any] = {}
        if raw_text:
            try:
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict):
                    body_dict = parsed
            except ValueError:
                pass
        probe: dict[str, Any] = {
            "ok": False,
            "status_code": code_int,
            "error": str(
                body_dict.get("error")
                or body_dict.get("message")
                or f"HTTP {code_int}"
            ).strip(),
        }
        if body_dict.get("error_code") or body_dict.get("code"):
            probe["error_code"] = str(body_dict.get("error_code") or body_dict.get("code"))
        if body_dict.get("status"):
            probe["status"] = str(body_dict["status"])
        is_q, q_reason = classify_ae_search_breaker_signal("", probe, {"error_message": probe["error"]})
        return {
            "ok": False,
            "is_error": True,
            "is_quota_or_rate_limit": is_q,
            "breaker_reason": q_reason,
            "status": "rate_limited" if is_q else "error",
            "error_code": "rate_limited" if is_q else "alphaengine_upstream_error",
            "error_message": (
                "AlphaEngine upstream rate limited; retry later."
                if is_q
                else f"AlphaEngine upstream returned HTTP {code_int}."
            ),
            "status_code": code_int,
            "sc_dict": {},
        }

    res_dict = dict(result_obj) if isinstance(result_obj, Mapping) else {}
    sc: dict[str, Any] | None = (
        dict(res_dict["structuredContent"])
        if isinstance(res_dict.get("structuredContent"), Mapping)
        else None
    )
    if sc is None:
        for blk in res_dict.get("content") or []:
            if isinstance(blk, Mapping) and isinstance(blk.get("text"), str):
                try:
                    cand = json.loads(blk["text"])
                    if isinstance(cand, dict):
                        sc = cand
                        break
                except ValueError:
                    continue

    envelope_for_unwrap: dict[str, Any] = {"data": res_dict}
    unwrapped = unwrap_upstream_error_info(envelope_for_unwrap)
    is_err = bool(res_dict.get("isError")) or bool(unwrapped["failed"])
    if is_err:
        probe_err: dict[str, Any] = {
            "ok": False,
            "data": res_dict,
            "status": unwrapped.get("status") or "",
            "error_code": unwrapped.get("error_code") or "",
            "error": unwrapped.get("error") or "",
        }
        if isinstance(sc, dict) and sc.get("status_code") is not None:
            probe_err["status_code"] = sc["status_code"]
        is_q, q_reason = classify_ae_search_breaker_signal(
            "", probe_err, {"error_message": unwrapped.get("error") or ""}
        )
        eff_status = "rate_limited" if is_q else (str(unwrapped.get("status") or "").strip().lower() or "error")
        if eff_status in NON_FAILURE_STATUS_WORDS:
            eff_status = "error"
        eff_code = (
            "rate_limited"
            if is_q
            else (str(unwrapped.get("error_code") or "").strip() or "alphaengine_upstream_error")
        )
        safe_msg = (
            "AlphaEngine upstream rate limited; retry later."
            if is_q
            else "AlphaEngine upstream returned an error."
        )
        return {
            "ok": False,
            "is_error": True,
            "is_quota_or_rate_limit": is_q,
            "breaker_reason": q_reason,
            "status": eff_status,
            "error_code": eff_code,
            "error_message": safe_msg,
            "status_code": probe_err.get("status_code"),
            "sc_dict": sc if isinstance(sc, dict) else {},
        }

    return {
        "ok": True,
        "is_error": False,
        "is_quota_or_rate_limit": False,
        "breaker_reason": "",
        "status": "ok",
        "error_code": "",
        "error_message": "",
        "status_code": None,
        "sc_dict": sc if isinstance(sc, dict) else {},
    }


# ---------------------------------------------------------------------------
# 11. Market-regime CSV reader with legacy validation (Item 6)
# ---------------------------------------------------------------------------


def read_market_regime_csv_sync(
    path: Path,
    *,
    file_cache: dict[str, tuple[int, int, Any]] | None = None,
) -> tuple[str, list[dict[str, str]] | None, str | None]:
    """Read and validate a market-regime CSV (`cn_leverage`) with `(mtime_ns, size)` caching.

    Rejects empty files, header-only files, missing `date` header/value, and malformed rows
    (extra or missing columns) with `status="invalid_source"`.
    """
    try:
        st = path.stat()
    except FileNotFoundError:
        return ("source_missing", None, f"Source file not found: {path.name}")
    except OSError as exc:
        return ("source_missing", None, f"Cannot access {path.name}: {type(exc).__name__}")
    if not path.is_file():
        return ("source_missing", None, f"Not a regular file: {path.name}")

    cache_key = f"csv:{path}"
    if file_cache is not None:
        cached = file_cache.get(cache_key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return ("ok", cached[2], None)

    try:
        raw_text = path.read_text(encoding="utf-8")
        lines = [ln for ln in raw_text.splitlines() if ln.strip()]
        if not lines:
            return ("invalid_source", None, f"Empty CSV in {path.name}")
        reader = csv.DictReader(lines, strict=True)
        if not reader.fieldnames or "date" not in reader.fieldnames:
            return ("invalid_source", None, f"Invalid CSV header in {path.name}")
        rows: list[dict[str, str]] = []
        for r in reader:
            if not isinstance(r, dict) or None in r or any(v is None for v in r.values()):
                return ("invalid_source", None, f"Malformed CSV row in {path.name}")
            if not str(r.get("date") or "").strip():
                return ("invalid_source", None, f"Missing date value in {path.name}")
            rows.append({str(k): str(v or "") for k, v in r.items() if k is not None})
    except FileNotFoundError:
        return ("source_missing", None, f"Source file not found: {path.name}")
    except Exception as exc:
        return ("invalid_source", None, f"Failed to parse CSV in {path.name}: {type(exc).__name__}")

    if not rows:
        return ("invalid_source", None, f"No data rows in {path.name}")

    if file_cache is not None:
        file_cache[cache_key] = (st.st_mtime_ns, st.st_size, rows)
    return ("ok", rows, None)


def normalize_research_host_url(raw_url: str) -> str:
    """Normalize a ``DALTON_RESEARCH_HOST_URL`` for direct host-side HTTP requests.

    When running on the Mac host (outside Docker), ``host.docker.internal`` in
    shared repo ``.env`` is mapped to loopback ``127.0.0.1`` so it reaches
    ``com.dalton.research-host`` directly without hitting proxy fake-IP DNS.
    """
    cleaned = str(raw_url or "").strip().rstrip("/")
    if not cleaned or (cleaned.startswith("${") and cleaned.endswith("}")):
        return ""
    in_docker = os.path.exists("/.dockerenv")
    if "{HOST_IP}" in cleaned:
        cleaned = cleaned.replace("{HOST_IP}", "host.docker.internal" if in_docker else "127.0.0.1")
    parsed = urllib.parse.urlsplit(cleaned)
    if (
        parsed.scheme
        and (parsed.hostname or "").lower() == "host.docker.internal"
        and not in_docker
    ):
        netloc = f"127.0.0.1:{parsed.port}" if parsed.port else "127.0.0.1"
        return urllib.parse.urlunsplit(
            (parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment)
        ).rstrip("/")
    return cleaned


__all__ = [
    "BUSINESS_NO_MATCH_REASONS",
    "FAILURE_STATUSES",
    "GENERIC_FAILURE_STATUSES",
    "LAST30DAYS_FORBIDDEN_QUERY_COMMANDS",
    "LAST30DAYS_FORBIDDEN_QUERY_PREFIXES",
    "NON_FAILURE_STATUS_WORDS",
    "SPECIFIC_FAILURE_STATUSES",
    "TMEET_ACTIONS",
    "TMEET_DATE_ONLY_RE",
    "TMEET_DAYS_RE",
    "TMEET_DEFAULT_LIMIT",
    "TMEET_EXPIRY_RE",
    "TMEET_FILE_ID_RE",
    "TMEET_HINT_ACTION",
    "TMEET_HINT_CONTRACT",
    "TMEET_HINT_FILE_ID",
    "TMEET_HINT_LOGIN",
    "TMEET_HINT_MISSING",
    "TMEET_HINT_ORDER",
    "TMEET_HINT_TIMEOUT",
    "TMEET_HINT_TRUNCATED",
    "TMEET_LANG_RE",
    "TMEET_LOGGED_IN_RE",
    "TMEET_MAX_LIMIT",
    "TMEET_NOT_LOGGED_RE",
    "TMEET_PAGE_CAP",
    "TMEET_PAGE_SIZE",
    "TMEET_PAGE_TOKEN_RE",
    "TMEET_PID_RE",
    "TMEET_QUERY_MAX",
    "TMEET_RECORD_KEYS",
    "TMEET_SHANGHAI",
    "TRANSCRIPT_NOTE",
    "TRANSCRIPT_NO_MATCH_HINT",
    "TRANSCRIPT_READ_WITH",
    "XREACH_CREATED_AT_FMT",
    "X_QUOTED_ID_KEYS",
    "alphaengine_usage_op",
    "build_alphaengine_usage_entry",
    "build_community_subprocess_env",
    "build_last30days_cmd",
    "build_transcript_coverage",
    "classify_ae_search_breaker_signal",
    "classify_financial_error",
    "classify_transcript_payload",
    "default_node_tool_bin",
    "default_private_cred_files",
    "extract_alphaengine_usage_count",
    "extract_transcript_candidates",
    "inspect_alphaengine_upstream_result",
    "is_business_no_match_reason",
    "is_within_openclaw_tree",
    "kill_process_group",
    "name_variants",
    "normalize_alphaengine_doc_id",
    "normalize_financial_script_output",
    "normalize_research_host_url",
    "normalize_x_timeline_output",
    "normalize_xreach_item",
    "parse_xreach_created_at",
    "parse_xreach_created_at_dt",
    "pg_is_alive",
    "pick_failure_status",
    "pinned_xreach_indices",
    "raw_xreach_utc_dt",
    "read_market_regime_csv_sync",
    "read_private_credential",
    "reap_process",
    "resolve_company_names_and_aliases",
    "resolve_node_tool_bin",
    "resolve_transcript_names_and_query",
    "sanitize_financial_payload",
    "terminate_and_reap_process",
    "ticker_company_name",
    "tmeet_allowed_keys",
    "tmeet_cli_text_failure",
    "tmeet_content_ok",
    "tmeet_copy_record",
    "tmeet_executor_nicks",
    "tmeet_failure",
    "tmeet_file_id",
    "tmeet_limit",
    "tmeet_message_success",
    "tmeet_minutes_view",
    "tmeet_paragraph_view",
    "tmeet_param_error",
    "tmeet_parse_auth_status",
    "tmeet_parse_content_result",
    "tmeet_parse_json",
    "tmeet_refresh_days",
    "tmeet_reject_extras",
    "tmeet_shanghai_iso",
    "tmeet_strip_avatar",
    "tmeet_todo_items",
    "unwrap_upstream_error_info",
    "validate_last30days_plan",
]
