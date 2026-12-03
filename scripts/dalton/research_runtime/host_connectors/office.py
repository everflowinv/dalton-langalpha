"""Commercial Office host connector (`/mcp/office`: `tmeet` 3 ops + `gcal` 4 ops + tracker-calendar internal callbacks).

Excluded from Standalone Core releases. Migrates exact parameter validation, CLI execution,
legacy_gws tracker-event markers/judgment/error contracts, official_mcp backend forwarding,
single-deadline timeouts, and internal admin callback semantics from `researchdata_bridge.py`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from scripts.dalton import bridge_subprocess_env
from src.dalton.capabilities import CapabilityId
from src.dalton.research_host.auth import CURRENT_CALLER_HEADERS
from src.dalton.research_host.connector_registry import ConnectorRegistry

_RUNTIME_DIR = str(Path(__file__).resolve().parent.parent)
if _RUNTIME_DIR not in sys.path:
    sys.path.insert(0, _RUNTIME_DIR)

import legacy_shared as _legacy_shared  # noqa: E402

logger = logging.getLogger("dalton-research-host.office")

_SHANGHAI = _legacy_shared.TMEET_SHANGHAI

# --- tmeet constants (reused directly from legacy_shared) ---
_TMEET_ACTIONS = frozenset(_legacy_shared.TMEET_ACTIONS)
_TMEET_FILE_ID_RE = _legacy_shared.TMEET_FILE_ID_RE
_TMEET_LANG_RE = _legacy_shared.TMEET_LANG_RE
_TMEET_PID_RE = _legacy_shared.TMEET_PID_RE
_TMEET_PAGE_TOKEN_RE = _legacy_shared.TMEET_PAGE_TOKEN_RE
_TMEET_NOT_LOGGED_RE = _legacy_shared.TMEET_NOT_LOGGED_RE
_TMEET_LOGGED_IN_RE = _legacy_shared.TMEET_LOGGED_IN_RE
_TMEET_PAGE_SIZE = _legacy_shared.TMEET_PAGE_SIZE
_TMEET_PAGE_CAP = _legacy_shared.TMEET_PAGE_CAP
_TMEET_DEFAULT_LIMIT = _legacy_shared.TMEET_DEFAULT_LIMIT
_TMEET_QUERY_MAX = _legacy_shared.TMEET_QUERY_MAX

# --- gcal constants (kept strictly identical to legacy `researchdata_bridge.py`) ---
_GCAL_MARKER = "Created by Dalton earnings tracker"
_GCAL_OLD_MARKERS = ("Scanned ", "扫描日期：")
_GCAL_TRACKER_SUMMARY_RE = re.compile(r"^.+ \([A-Z0-9.]+\) Earnings — ")
_GCAL_QUERY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_GCAL_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{5,128}$")
_GCAL_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_GCAL_AUTH_RE = re.compile(r"auth\s+login", re.IGNORECASE)
_GCAL_STATUS_RE = re.compile(r"\b(401|403|404|410)\b")
_GCAL_SUMMARY_MAX = 300
_GCAL_DESCRIPTION_MAX = 8000
_GCAL_DEFAULT_LIMIT = 50
_GCAL_MAX_LIMIT = 250
_GCAL_MAX_WINDOW = timedelta(days=400)
_GCAL_ALLOWED_OPS = frozenset({"list_events", "insert_event", "delete_event", "health_check"})
_GCAL_LEGACY_ADMIN_OPS = _GCAL_ALLOWED_OPS | frozenset({"get_event"})
_GCAL_COMMON_KEYS = {"route", "operation", "timeout", "mode"}
_GCAL_OP_KEYS = {
    "list_events": {"query", "time_min", "time_max", "limit"},
    "insert_event": {"summary", "description", "start", "end"},
    "delete_event": {"event_id"},
    "get_event": {"event_id"},
    "health_check": set(),
}

_GCAL_HINT_CALENDAR = "日历未配置。请在宿主机设置 DALTON_GCAL_CALENDAR_ID。"
_GCAL_HINT_MISSING = "宿主机上没有 gws 可执行文件。请检查 DALTON_GWS_BIN。"
_GCAL_HINT_LOGIN = "需要在宿主机重新登录 gws。本路由不提供登录。"
_GCAL_HINT_TIMEOUT = "gws 调用超时。可稍后重试。"
_GCAL_HINT_RESPONSE = "gws 的输出不是 JSON。请核对 CLI。"
_GCAL_HINT_WINDOW = "time_min 到 time_max 的窗口不能超过 400 天。"
_GCAL_HINT_ORDER = "time_min 必须早于 time_max。"
_GCAL_HINT_TIME = "time_min 和 time_max 需为 YYYY-MM-DD 或带时区的 ISO 时间。"
_GCAL_HINT_SHAPE = 'start 和 end 只能是 {"date": "YYYY-MM-DD"} 或 {"dateTime", "timeZone"}。'
_GCAL_HINT_WHEN_ORDER = "end 必须晚于 start。"
_GCAL_HINT_REFUSED = "该事件不是财报跟踪事件，已拒绝删除。"
_GCAL_HINT_NOT_FOUND = "日历里没有这个事件。"
_GCAL_HINT_UPSTREAM = "gws 调用失败。"
_GCAL_HINT_QUERY = "query 只能是单个 ticker 或短串。"
_GCAL_HINT_LIMIT = "limit 只能是 1 到 250 的整数。"
_GCAL_HINT_SUMMARY = "summary 只能是 1 到 300 个字符的字符串。"
_GCAL_HINT_SUMMARY_FORMAT = "summary 必须是「名称 (代码) Earnings — 」这种财报跟踪标题。"
_GCAL_HINT_DESCRIPTION = "description 只能是不超过 8000 个字符的字符串。"
_GCAL_HINT_EVENT_ID = "event_id 只能是 5 到 128 位字母、数字、下划线或连字符。"

ExecRunner = Callable[[list[str], float], Awaitable[tuple[int, bytes, bytes]]]


async def _terminate_proc(proc: asyncio.subprocess.Process, grace_s: float = 2.0) -> None:
    await _legacy_shared.terminate_and_reap_process(proc, term_timeout_s=grace_s)


def _remaining_or_timeout(deadline_mono: float) -> float:
    rem = deadline_mono - time.monotonic()
    if rem <= 0:
        raise asyncio.TimeoutError()
    return rem


def _resolve_timeout_s(arguments: dict[str, Any], *, default_s: float, max_s: float) -> float:
    raw_t = arguments.get("timeout")
    eff = (
        min(max_s, max(0.05, float(raw_t)))
        if isinstance(raw_t, (int, float)) and not isinstance(raw_t, bool)
        else default_s
    )
    hdrs = CURRENT_CALLER_HEADERS.get() or {}
    raw_ms = str(hdrs.get("x-dalton-request-timeout-ms") or "").strip()
    if raw_ms:
        try:
            hdr_s = float(raw_ms) / 1000.0
            if hdr_s > 0:
                eff = min(eff, max(0.05, hdr_s))
        except ValueError:
            pass
    return eff


def _parse_json_output(raw: str) -> Any:
    text = raw.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        pass
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        s = line.lstrip()
        if not s.startswith("{") and not s.startswith("["):
            continue
        try:
            return json.loads("\n".join(lines[idx:]))
        except ValueError:
            continue
    return None


def _gcal_failure(
    status: str,
    error_code: str,
    hint: str,
    category: str,
    *,
    error: str | None = None,
) -> dict[str, Any]:
    return {
        "ok": False,
        "status": status,
        "error_code": error_code,
        "error_category": category,
        "error": error or hint,
        "hint": hint,
        "data": None,
    }


def _gcal_param_error(hint: str, *, error_code: str = "invalid_arguments") -> dict[str, Any]:
    return _gcal_failure("invalid_arguments", error_code, hint, "参数错误")


def _gcal_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _gcal_limit(value: Any) -> int:
    if value is None:
        return _GCAL_DEFAULT_LIMIT
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("bad limit")
    if value < 1 or value > _GCAL_MAX_LIMIT:
        raise ValueError("bad limit")
    return value


def _gcal_parse_bound(raw: Any) -> tuple[datetime, str]:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("invalid bound")
    text = raw.strip()
    if _GCAL_DATE_RE.fullmatch(text):
        parsed = datetime.fromisoformat(text).replace(tzinfo=timezone.utc)
        return parsed, f"{text}T00:00:00Z"
    probe = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(probe)
    except ValueError as exc:
        raise ValueError("bad time") from exc
    if parsed.tzinfo is None:
        raise ValueError("naive")
    return parsed.astimezone(timezone.utc), text


def _gcal_when(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("shape")
    if set(value) == {"date"}:
        day = value.get("date")
        if not isinstance(day, str) or _GCAL_DATE_RE.fullmatch(day) is None:
            raise ValueError("shape")
        date.fromisoformat(day)
        return {"date": day}
    if set(value) == {"dateTime", "timeZone"}:
        stamp = value.get("dateTime")
        zone = value.get("timeZone")
        if not isinstance(stamp, str) or not stamp.strip():
            raise ValueError("shape")
        if not isinstance(zone, str) or not zone.strip():
            raise ValueError("shape")
        probe = stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp
        try:
            datetime.fromisoformat(probe)
            ZoneInfo(zone)
        except (KeyError, ValueError) as exc:
            raise ValueError("shape") from exc
        return {"dateTime": stamp, "timeZone": zone}
    raise ValueError("shape")


def _gcal_stamp(value: dict[str, str]) -> datetime:
    stamp = value["dateTime"]
    probe = stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp
    parsed = datetime.fromisoformat(probe)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(value["timeZone"]))
    return parsed


def _gcal_when_before(start: dict[str, str], end: dict[str, str]) -> bool:
    if "date" in start or "date" in end:
        if "date" not in start or "date" not in end:
            raise ValueError("shape")
        return date.fromisoformat(start["date"]) < date.fromisoformat(end["date"])
    return _gcal_stamp(start) < _gcal_stamp(end)


def _gcal_with_marker(description: str) -> str:
    text = description.rstrip()
    lines = text.splitlines()
    if lines and lines[-1].strip() == _GCAL_MARKER:
        return text
    if not text:
        return _GCAL_MARKER
    return f"{text}\n{_GCAL_MARKER}"


def _gcal_copy_when(value: Any) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    if isinstance(value.get("date"), str):
        return {"date": value["date"]}
    copied: dict[str, str] = {}
    if isinstance(value.get("dateTime"), str):
        copied["dateTime"] = value["dateTime"]
    if isinstance(value.get("timeZone"), str):
        copied["timeZone"] = value["timeZone"]
    return copied or None


def _gcal_normalize_event(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    eid = item.get("id")
    if not isinstance(eid, str) or not eid.strip():
        return None
    summary = item.get("summary") if isinstance(item.get("summary"), str) else ""
    description = item.get("description") if isinstance(item.get("description"), str) else ""
    return {
        "id": eid.strip(),
        "summary": summary,
        "description": description,
        "start": _gcal_copy_when(item.get("start")),
        "end": _gcal_copy_when(item.get("end")),
    }


def _gcal_is_tracker(event: dict[str, Any]) -> bool:
    summary = event.get("summary") if isinstance(event.get("summary"), str) else ""
    description = event.get("description") if isinstance(event.get("description"), str) else ""
    if _GCAL_TRACKER_SUMMARY_RE.match(summary) is None:
        return False
    if _GCAL_MARKER in description:
        return True
    return any(marker in description for marker in _GCAL_OLD_MARKERS)


def _gcal_error_code(parsed: Any) -> int | None:
    if not isinstance(parsed, dict):
        return None
    err = parsed.get("error")
    raw = err.get("code") if isinstance(err, dict) else parsed.get("code")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int) and raw in (401, 403, 404, 410):
        return raw
    if isinstance(raw, str) and raw.strip() in {"401", "403", "404", "410"}:
        return int(raw.strip())
    return None


def _gcal_transport_failure(
    returncode: int,
    stdout: str,
    stderr: str,
    parsed: Any,
    *,
    allow_empty: bool,
) -> dict[str, Any] | None:
    if allow_empty and returncode == 0 and parsed is None and not stdout.strip():
        return None
    combined = f"{stdout}\n{stderr}"
    code = _gcal_error_code(parsed)
    structured_ok = returncode == 0 and parsed is not None and code is None
    if not structured_ok:
        m_status = _GCAL_STATUS_RE.search(combined)
        status_tok = m_status.group(1) if m_status else ""
        if code in (401, 403) or _GCAL_AUTH_RE.search(combined) or status_tok in {"401", "403"}:
            return _gcal_failure("not_logged_in", "not_logged_in", _GCAL_HINT_LOGIN, "权限或额度")
        if code in (404, 410) or status_tok in {"404", "410"}:
            return _gcal_failure("event_not_found", "event_not_found", _GCAL_HINT_NOT_FOUND, "没有匹配")
        if parsed is None:
            return _gcal_failure("invalid_response", "invalid_response", _GCAL_HINT_RESPONSE, "上游不可用")
        if returncode != 0:
            return _gcal_failure("error", "upstream_error", _GCAL_HINT_UPSTREAM, "上游不可用")
    return None


def _gcal_items(parsed: Any) -> list[Any] | None:
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
        return parsed["items"]
    if isinstance(parsed, dict) and "error" not in parsed and "id" not in parsed:
        return []
    return None


def _gcal_reject_extras(operation: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
    allowed = _GCAL_COMMON_KEYS | _GCAL_OP_KEYS.get(operation, set())
    unknown = sorted(key for key, value in arguments.items() if value is not None and key not in allowed)
    if not unknown:
        return None
    hint = f"本操作不接受参数 {unknown}。"
    return _gcal_param_error(hint, error_code="unknown_parameters")


def _gcal_missing(operation: str, arguments: dict[str, Any]) -> str | None:
    required = {
        "list_events": ("time_min", "time_max"),
        "insert_event": ("summary", "description", "start", "end"),
        "delete_event": ("event_id",),
        "get_event": ("event_id",),
        "health_check": (),
    }.get(operation)
    if required is None:
        return "gcal 只提供 list_events、insert_event、delete_event、health_check。"
    missing = [key for key in required if arguments.get(key) is None]
    if missing:
        return f"{operation} 需要 {'、'.join(missing)}。"
    return None


def _gcal_redact(obj: Any, calendar_id: str) -> Any:
    if not calendar_id:
        return obj
    if isinstance(obj, str):
        return obj.replace(calendar_id, "[calendar]")
    if isinstance(obj, list):
        return [_gcal_redact(x, calendar_id) for x in obj]
    if isinstance(obj, dict):
        return {k: _gcal_redact(v, calendar_id) for k, v in obj.items()}
    return obj


def _extract_gws_account_from_dict(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    for key in ("email", "user_email", "account_email", "account", "user", "active_account", "sub"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            nested = _extract_gws_account_from_dict(val)
            if nested:
                return nested
    return None


class OfficeConnector:
    """Host-side Office connector (`/mcp/office`: `tmeet` + `gcal` + internal callbacks)."""

    route_id = "office"
    server_name = "dalton_office"
    required_capabilities = (CapabilityId.FUND_AUTOMATIONS,)
    require_all_capabilities = True
    external_readable = False
    label_zh = "办公协作（会议与日历）"
    label_en = "Office (Meetings & Calendar)"
    description_zh = "腾讯会议录制纪要与内部财报跟踪日历；打开后同时包含日历的新增和删除。"
    description_en = (
        "Recorded meeting minutes/transcripts and internal earnings tracker calendar; "
        "when enabled, also includes creating and deleting calendar events."
    )

    def __init__(
        self,
        *,
        data_root: Path | str,
        tmeet_bin: Path | str | None = None,
        gws_bin: Path | str | None = None,
        backend_internal_url: str | None = None,
        admin_token: str = "",
        environ: Mapping[str, str] | None = None,
        tmeet_runner: ExecRunner | None = None,
        gws_runner: ExecRunner | None = None,
        http_client_factory: Callable[..., httpx.AsyncClient] | None = None,
    ) -> None:
        self.data_root = Path(data_root).expanduser().resolve()
        env = os.environ if environ is None else environ
        self._env = dict(env)
        self.tmeet_bin = _legacy_shared.resolve_node_tool_bin(
            "tmeet",
            env_var="DALTON_TMEET_BIN",
            research_home=self.data_root,
            environ=env,
            explicit=tmeet_bin,
        )
        self.gws_bin = _legacy_shared.resolve_node_tool_bin(
            "gws",
            env_var="DALTON_GWS_BIN",
            research_home=self.data_root,
            environ=env,
            explicit=gws_bin,
        )
        raw_backend = str(backend_internal_url or env.get("DALTON_BACKEND_INTERNAL_URL") or "").strip().rstrip("/")
        self.backend_internal_url = raw_backend or (
            "http://backend:8000" if os.path.exists("/.dockerenv") else "http://127.0.0.1:8000"
        )
        self.admin_token = str(
            admin_token
            or env.get("DALTON_RESEARCH_ADMIN_TOKEN")
            or env.get("DALTON_BRIDGE_ADMIN_TOKEN")
            or ""
        ).strip()
        self._tmeet_runner = tmeet_runner
        self._gws_runner = gws_runner
        self._http_client_factory = http_client_factory or httpx.AsyncClient
        self._inflight: int = 0

    @property
    def inflight(self) -> int:
        return self._inflight

    def _calendar_id(self) -> str:
        return str(os.environ.get("DALTON_GCAL_CALENDAR_ID") or self._env.get("DALTON_GCAL_CALENDAR_ID") or "").strip()

    def _gcal_backend_mode(self) -> str:
        raw = str(os.environ.get("DALTON_GCAL_BACKEND") or self._env.get("DALTON_GCAL_BACKEND") or "").strip().lower()
        return raw or "legacy_gws"

    def _build_cli_env(self, bin_path: Path) -> dict[str, str]:
        env = bridge_subprocess_env.build_nonarchive_subprocess_env(
            os.environ,
            drop_keys=(
                "DALTON_GCAL_CALENDAR_ID",
                "DALTON_RESEARCH_HOST_TOKEN",
                "DALTON_RESEARCH_HOST_ADMIN_TOKEN",
                "DALTON_RESEARCH_TOKEN",
            ),
        )
        env = {
            k: v
            for k, v in env.items()
            if k != "CLAUDECODE" and not k.startswith("CLAUDE_CODE_")
        }
        bin_dir = str(bin_path.parent)
        current = env.get("PATH", "")
        env["PATH"] = bin_dir if not current else f"{bin_dir}{os.pathsep}{current}"
        return env

    async def _exec_tmeet(self, argv: list[str], deadline_mono: float) -> tuple[int, bytes, bytes]:
        rem = _remaining_or_timeout(deadline_mono)
        self._inflight += 1
        try:
            if self._tmeet_runner is not None:
                return await asyncio.wait_for(self._tmeet_runner(argv, rem), timeout=rem)
            env = self._build_cli_env(self.tmeet_bin)
            proc = await asyncio.create_subprocess_exec(
                *argv,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            try:
                out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=_remaining_or_timeout(deadline_mono))
            except BaseException:
                await _terminate_proc(proc)
                raise
            return (proc.returncode if isinstance(proc.returncode, int) else 1), out_b or b"", err_b or b""
        finally:
            self._inflight = max(0, self._inflight - 1)

    async def _exec_gws(self, argv: list[str], deadline_mono: float) -> tuple[int, bytes, bytes]:
        rem = _remaining_or_timeout(deadline_mono)
        self._inflight += 1
        try:
            if self._gws_runner is not None:
                return await asyncio.wait_for(self._gws_runner(argv, rem), timeout=rem)
            env = self._build_cli_env(self.gws_bin)
            with tempfile.TemporaryDirectory(prefix="dalton-gws-") as cwd:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    cwd=cwd,
                    env=env,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                )
                try:
                    out_b, err_b = await asyncio.wait_for(
                        proc.communicate(), timeout=_remaining_or_timeout(deadline_mono)
                    )
                except BaseException:
                    await _terminate_proc(proc)
                    raise
            return (proc.returncode if isinstance(proc.returncode, int) else 1), out_b or b"", err_b or b""
        finally:
            self._inflight = max(0, self._inflight - 1)

    def list_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "tmeet",
                "description": "Tencent Meeting CLI wrapper (`auth_status`, `record_search`, `record_content`).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "operation": {
                            "type": "string",
                            "enum": ["auth_status", "record_search", "record_content"],
                            "default": "auth_status",
                        },
                        "start": {"type": "string"},
                        "end": {"type": "string"},
                        "query": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                        "record_file_id": {"type": "string"},
                        "action": {"type": "string", "enum": ["minutes", "todos", "transcript"]},
                        "lang": {"type": "string", "default": "zh"},
                        "pid": {"type": "string"},
                        "timeout": {"type": "integer", "minimum": 1, "maximum": 180},
                    },
                },
            },
            {
                "name": "gcal",
                "description": "Dedicated earnings tracker Google Calendar (`list_events`, `insert_event`, `delete_event`, `health_check`).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "operation": {
                            "type": "string",
                            "enum": ["list_events", "insert_event", "delete_event", "health_check"],
                            "default": "list_events",
                        },
                        "query": {"type": "string"},
                        "time_min": {"type": "string"},
                        "time_max": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 250},
                        "summary": {"type": "string"},
                        "description": {"type": "string"},
                        "start": {"type": "object"},
                        "end": {"type": "object"},
                        "event_id": {"type": "string"},
                        "timeout": {"type": "integer", "minimum": 1, "maximum": 120},
                    },
                },
            },
        ]

    # --- tmeet handlers ---

    async def _run_tmeet(self, arguments: dict[str, Any], deadline_mono: float) -> dict[str, Any]:
        op = str(arguments.get("operation") or "auth_status").strip() or "auth_status"
        extra = _legacy_shared.tmeet_reject_extras(op, arguments)
        if extra is not None:
            return extra
        if op not in ("auth_status", "record_search", "record_content"):
            return _legacy_shared.tmeet_param_error("tmeet 只提供 auth_status、record_search、record_content。")
        if self._tmeet_runner is None and not self.tmeet_bin.is_file():
            return {"ok": False, "status": "source_missing", "error_code": "source_missing", "error": "tmeet binary missing"}
        bin_path = str(self.tmeet_bin)
        if op == "auth_status":
            _rc, out_b, err_b = await self._exec_tmeet([bin_path, "auth", "status"], deadline_mono)
            stdout_text = out_b.decode("utf-8", errors="replace")
            stderr_text = err_b.decode("utf-8", errors="replace")
            return _legacy_shared.tmeet_parse_auth_status(stdout_text, stderr_text)

        if op == "record_search":
            if not isinstance(arguments.get("start"), str) or not isinstance(arguments.get("end"), str):
                return _legacy_shared.tmeet_param_error("record_search 需要 start 和 end。")
            try:
                start_iso = _legacy_shared.tmeet_shanghai_iso(arguments.get("start"), end=False)
                end_iso = _legacy_shared.tmeet_shanghai_iso(arguments.get("end"), end=True)
            except ValueError:
                return _legacy_shared.tmeet_param_error("record_search 需要合法的 start 与 end。")
            if datetime.fromisoformat(start_iso) > datetime.fromisoformat(end_iso):
                return _legacy_shared.tmeet_param_error(_legacy_shared.TMEET_HINT_ORDER)
            query_raw = arguments.get("query")
            if query_raw is not None and not isinstance(query_raw, str):
                return _legacy_shared.tmeet_param_error("query 只能是字符串。")
            query_text = query_raw.strip() if isinstance(query_raw, str) else ""
            if len(query_text) > _TMEET_QUERY_MAX:
                return _legacy_shared.tmeet_param_error("query 最长 200 个字符。")
            try:
                limit = _legacy_shared.tmeet_limit(arguments.get("limit"), default=_TMEET_DEFAULT_LIMIT)
            except ValueError:
                return _legacy_shared.tmeet_param_error("limit 只能是 1 到 100 的整数。")
            if limit is None:
                return _legacy_shared.tmeet_param_error("limit 只能是 1 到 100 的整数。")
            collected: list[dict[str, Any]] = []
            page_token: str | None = None
            pages = 0
            truncated = False
            while pages < _TMEET_PAGE_CAP:
                _remaining_or_timeout(deadline_mono)
                argv = [
                    bin_path, "record", "search",
                    "--start", start_iso,
                    "--end", end_iso,
                    "--page-size", str(_TMEET_PAGE_SIZE),
                    "--format", "json",
                ]
                if page_token is not None:
                    argv.extend(["--page-token", page_token])
                rc, out_b, err_b = await self._exec_tmeet(argv, deadline_mono)
                stdout_text = out_b.decode("utf-8", errors="replace")
                stderr_text = err_b.decode("utf-8", errors="replace")
                parsed = _legacy_shared.tmeet_parse_json(stdout_text) if rc == 0 else None
                data = parsed.get("data") if isinstance(parsed, dict) else None
                records = data.get("records") if isinstance(data, dict) else None
                if not isinstance(records, list):
                    failure = _legacy_shared.tmeet_cli_text_failure(stdout_text, stderr_text)
                    if failure is not None:
                        return failure
                    return _legacy_shared.tmeet_failure(
                        "cli_contract_changed", "cli_contract_changed", _legacy_shared.TMEET_HINT_CONTRACT, "上游不可用"
                    )
                for rec in records:
                    if not isinstance(rec, dict):
                        continue
                    copied = _legacy_shared.tmeet_copy_record(rec)
                    subject = str(copied.get("subject") or "")
                    if query_text and query_text.casefold() not in subject.casefold():
                        continue
                    collected.append(copied)
                pages += 1
                if not bool(data.get("has_more")):
                    break
                if pages >= _TMEET_PAGE_CAP:
                    truncated = True
                    break
                tok_raw = data.get("next_page_token")
                tok = tok_raw if isinstance(tok_raw, str) else ""
                if not _TMEET_PAGE_TOKEN_RE.fullmatch(tok):
                    return _legacy_shared.tmeet_failure(
                        "cli_contract_changed", "cli_contract_changed", _legacy_shared.TMEET_HINT_CONTRACT, "上游不可用"
                    )
                page_token = tok
            page_capped = truncated
            if len(collected) > limit:
                collected = collected[:limit]
                truncated = True
            search_out: dict[str, Any] = {
                "ok": True,
                "status": "ok",
                "data": {
                    "records": collected,
                    "record_count": len(collected),
                    "truncated": truncated,
                    "pages_scanned": pages,
                },
            }
            if truncated:
                search_out["hint"] = (
                    _legacy_shared.TMEET_HINT_TRUNCATED if page_capped else "结果已按 limit 截断。"
                )
            return search_out

        # record_content
        action = arguments.get("action")
        if not isinstance(action, str) or action not in _TMEET_ACTIONS:
            return _legacy_shared.tmeet_param_error(_legacy_shared.TMEET_HINT_ACTION)
        try:
            rfid = _legacy_shared.tmeet_file_id(arguments.get("record_file_id"))
        except ValueError:
            return _legacy_shared.tmeet_param_error(_legacy_shared.TMEET_HINT_FILE_ID)
        argv = [bin_path, "record", "content", "--action", action, "--record-file-id", rfid]
        if action in ("minutes", "todos"):
            lang = arguments.get("lang") if arguments.get("lang") is not None else "zh"
            if not isinstance(lang, str) or not _TMEET_LANG_RE.fullmatch(lang):
                return _legacy_shared.tmeet_param_error("lang 只能是语言代码，例如 zh。")
            argv.extend(["--lang", lang])
        elif action == "transcript":
            if arguments.get("pid") is not None:
                pid = arguments["pid"]
                if not isinstance(pid, str) or not _TMEET_PID_RE.fullmatch(pid):
                    return _legacy_shared.tmeet_param_error("pid 只能是数字字符串。")
                argv.extend(["--pid", pid])
            if arguments.get("limit") is not None:
                try:
                    t_limit = _legacy_shared.tmeet_limit(arguments.get("limit"), default=None)
                except ValueError:
                    return _legacy_shared.tmeet_param_error("limit 只能是 1 到 100 的整数。")
                if t_limit is not None:
                    argv.extend(["--limit", str(t_limit)])
        rc, out_b, err_b = await self._exec_tmeet(argv, deadline_mono)
        stdout_text = out_b.decode("utf-8", errors="replace")
        stderr_text = err_b.decode("utf-8", errors="replace")
        content_res = _legacy_shared.tmeet_parse_content_result(
            rc,
            stdout_text,
            stderr_text,
            action=action,
            record_file_id=rfid,
        )
        if not content_res.get("ok"):
            return content_res
        return {
            **content_res,
            "_sources": [
                {
                    "document_id": f"tmeet:{rfid}:{action}",
                    "identifier": f"tmeet:{rfid}:{action}",
                    "route": "tmeet",
                    "source_type": "research_doc",
                    "identity": "internal_note",
                    "detail": f"tmeet_{action}",
                    "publisher": "Tencent Meeting",
                    "provider": "dalton_office:tmeet",
                    "title": f"tmeet {action} {rfid}",
                    "private": True,
                }
            ],
        }

    # --- gcal handlers (legacy_gws & official_mcp) ---

    async def _gcal_invoke(
        self,
        argv: list[str],
        deadline_mono: float,
        *,
        allow_empty: bool,
    ) -> tuple[Any, dict[str, Any] | None]:
        returncode, stdout_bytes, stderr_bytes = await self._exec_gws(argv, deadline_mono)
        stdout = stdout_bytes.decode("utf-8", errors="replace")
        stderr = stderr_bytes.decode("utf-8", errors="replace")
        parsed = _parse_json_output(stdout)
        failure = _gcal_transport_failure(
            returncode, stdout, stderr, parsed, allow_empty=allow_empty
        )
        return parsed, failure

    async def _gcal_list(
        self,
        bin_path: str,
        calendar_id: str,
        arguments: dict[str, Any],
        deadline_mono: float,
    ) -> dict[str, Any]:
        try:
            start_dt, start_text = _gcal_parse_bound(arguments.get("time_min"))
            end_dt, end_text = _gcal_parse_bound(arguments.get("time_max"))
        except ValueError:
            return _gcal_param_error(_GCAL_HINT_TIME)
        if end_dt <= start_dt:
            return _gcal_param_error(_GCAL_HINT_ORDER)
        if (end_dt - start_dt) > _GCAL_MAX_WINDOW:
            return _gcal_param_error(_GCAL_HINT_WINDOW)
        query = arguments.get("query")
        if query is not None and (not isinstance(query, str) or _GCAL_QUERY_RE.fullmatch(query) is None):
            return _gcal_param_error(_GCAL_HINT_QUERY)
        try:
            limit = _gcal_limit(arguments.get("limit"))
        except ValueError:
            return _gcal_param_error(_GCAL_HINT_LIMIT)
        params: dict[str, Any] = {
            "calendarId": calendar_id,
            "maxResults": limit,
            "singleEvents": True,
            "timeMax": end_text,
            "timeMin": start_text,
        }
        if isinstance(query, str):
            params["q"] = query
        parsed, failure = await self._gcal_invoke(
            [bin_path, "calendar", "events", "list", "--params", _gcal_json(params)],
            deadline_mono,
            allow_empty=False,
        )
        if failure is not None:
            return failure
        items = _gcal_items(parsed)
        if items is None:
            return _gcal_failure("invalid_response", "invalid_response", _GCAL_HINT_RESPONSE, "上游不可用")
        events = [ev for it in items if (ev := _gcal_normalize_event(it)) is not None]
        data: dict[str, Any] = {"events": events, "event_count": len(events)}
        if isinstance(parsed, dict) and parsed.get("nextPageToken"):
            data["truncated"] = True
        return {"ok": True, "status": "ok", "data": data}

    async def _gcal_insert(
        self,
        bin_path: str,
        calendar_id: str,
        arguments: dict[str, Any],
        deadline_mono: float,
    ) -> dict[str, Any]:
        summary = arguments.get("summary")
        description = arguments.get("description")
        if not isinstance(summary, str) or not summary.strip() or len(summary) > _GCAL_SUMMARY_MAX:
            return _gcal_param_error(_GCAL_HINT_SUMMARY)
        if _GCAL_TRACKER_SUMMARY_RE.match(summary.strip()) is None:
            return _gcal_param_error(_GCAL_HINT_SUMMARY_FORMAT)
        if not isinstance(description, str) or len(description) > _GCAL_DESCRIPTION_MAX:
            return _gcal_param_error(_GCAL_HINT_DESCRIPTION)
        try:
            start = _gcal_when(arguments.get("start"))
            end = _gcal_when(arguments.get("end"))
            ordered = _gcal_when_before(start, end)
        except ValueError:
            return _gcal_param_error(_GCAL_HINT_SHAPE)
        if not ordered:
            return _gcal_param_error(_GCAL_HINT_WHEN_ORDER)
        body = {
            "description": _gcal_with_marker(description),
            "end": end,
            "start": start,
            "summary": summary.strip(),
        }
        parsed, failure = await self._gcal_invoke(
            [
                bin_path, "calendar", "events", "insert",
                "--params", _gcal_json({"calendarId": calendar_id}),
                "--json", _gcal_json(body),
            ],
            deadline_mono,
            allow_empty=False,
        )
        if failure is not None:
            return failure
        event = _gcal_normalize_event(parsed)
        if event is None and isinstance(parsed, dict):
            event = _gcal_normalize_event(parsed.get("event") or parsed.get("data"))
        if event is None:
            return _gcal_failure("invalid_response", "invalid_response", _GCAL_HINT_RESPONSE, "上游不可用")
        if _GCAL_MARKER not in event["description"]:
            event["description"] = _gcal_with_marker(event["description"])
        return {"ok": True, "status": "ok", "data": event}

    async def _gcal_delete(
        self,
        bin_path: str,
        calendar_id: str,
        arguments: dict[str, Any],
        deadline_mono: float,
    ) -> dict[str, Any]:
        event_id = arguments.get("event_id")
        if not isinstance(event_id, str) or _GCAL_EVENT_ID_RE.fullmatch(event_id) is None:
            return _gcal_param_error(_GCAL_HINT_EVENT_ID)
        parsed, failure = await self._gcal_invoke(
            [
                bin_path, "calendar", "events", "get",
                "--params", _gcal_json({"calendarId": calendar_id, "eventId": event_id}),
            ],
            deadline_mono,
            allow_empty=False,
        )
        if failure is not None:
            return failure
        if not isinstance(parsed, dict) or not _gcal_is_tracker(parsed):
            return _gcal_failure(
                "refused_not_tracker_event",
                "refused_not_tracker_event",
                _GCAL_HINT_REFUSED,
                "没有匹配",
            )
        _deleted, delete_failure = await self._gcal_invoke(
            [
                bin_path, "calendar", "events", "delete",
                "--params", _gcal_json({"calendarId": calendar_id, "eventId": event_id}),
            ],
            deadline_mono,
            allow_empty=True,
        )
        if delete_failure is not None:
            return delete_failure
        return {"ok": True, "status": "ok", "data": {"deleted": True, "id": event_id}}

    async def _gcal_health_check(
        self,
        bin_path: str,
        calendar_id: str,
        deadline_mono: float,
    ) -> dict[str, Any]:
        now_utc = datetime.now(timezone.utc).replace(microsecond=0)
        probe_args = {
            "time_min": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "time_max": (now_utc + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "limit": 1,
        }
        res = await self._gcal_list(bin_path, calendar_id, probe_args, deadline_mono)
        if res.get("ok") is True:
            return {"ok": True, "status": "ok", "data": {"calendar_ok": True, "backend": "legacy_gws"}}
        out = dict(res)
        out["ok"] = False
        out["data"] = {"calendar_ok": False, "backend": "legacy_gws"}
        return out

    async def _gcal_get_event(
        self,
        bin_path: str,
        calendar_id: str,
        arguments: dict[str, Any],
        deadline_mono: float,
    ) -> dict[str, Any]:
        event_id = arguments.get("event_id")
        if not isinstance(event_id, str) or _GCAL_EVENT_ID_RE.fullmatch(event_id) is None:
            return _gcal_param_error(_GCAL_HINT_EVENT_ID)
        parsed, failure = await self._gcal_invoke(
            [
                bin_path, "calendar", "events", "get",
                "--params", _gcal_json({"calendarId": calendar_id, "eventId": event_id}),
            ],
            deadline_mono,
            allow_empty=False,
        )
        if failure is not None:
            return failure
        event = _gcal_normalize_event(parsed)
        if event is None and isinstance(parsed, dict):
            event = _gcal_normalize_event(parsed.get("event") or parsed.get("data"))
        if event is None:
            return _gcal_failure("invalid_response", "invalid_response", _GCAL_HINT_RESPONSE, "上游不可用")
        return {"ok": True, "status": "ok", "data": event}

    async def _run_gcal_local(
        self,
        operation: str,
        arguments: dict[str, Any],
        deadline_mono: float,
        *,
        allow_admin_ops: bool = False,
    ) -> dict[str, Any]:
        allowed_ops = _GCAL_LEGACY_ADMIN_OPS if allow_admin_ops else _GCAL_ALLOWED_OPS
        if operation not in allowed_ops:
            return _gcal_param_error("gcal 只提供 list_events、insert_event、delete_event、health_check。")
        extra = _gcal_reject_extras(operation, arguments)
        if extra is not None:
            return extra
        missing = _gcal_missing(operation, arguments)
        if missing is not None:
            return _gcal_param_error(missing)
        calendar_id = self._calendar_id()
        if not calendar_id:
            res = _gcal_failure("source_missing", "source_missing", _GCAL_HINT_CALENDAR, "上游不可用")
            if operation == "health_check":
                res["data"] = {"calendar_ok": False, "backend": "legacy_gws"}
            return res
        if self._gws_runner is None and not self.gws_bin.is_file():
            res = _gcal_failure("source_missing", "source_missing", _GCAL_HINT_MISSING, "上游不可用")
            if operation == "health_check":
                res["data"] = {"calendar_ok": False, "backend": "legacy_gws"}
            return res
        bin_path = str(self.gws_bin)
        if operation == "health_check":
            return await self._gcal_health_check(bin_path, calendar_id, deadline_mono)
        if operation == "list_events":
            return await self._gcal_list(bin_path, calendar_id, arguments, deadline_mono)
        if operation == "insert_event":
            return await self._gcal_insert(bin_path, calendar_id, arguments, deadline_mono)
        if operation == "get_event":
            return await self._gcal_get_event(bin_path, calendar_id, arguments, deadline_mono)
        return await self._gcal_delete(bin_path, calendar_id, arguments, deadline_mono)

    async def _gcal_forward_to_backend(
        self,
        operation: str,
        arguments: dict[str, Any],
        deadline_mono: float,
        raw_caller_token: str,
    ) -> tuple[dict[str, Any], str]:
        rem = _remaining_or_timeout(deadline_mono)
        total_timeout = min(max(rem, 0.05), 30.0)
        url = f"{self.backend_internal_url}/api/v1/dalton/mcp/tracker-calendar"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.admin_token}",
            "X-Dalton-Research-Admin-Token": self.admin_token,
            "X-Dalton-Bridge-Token": self.admin_token,
            "X-Dalton-Caller-Scope": "per-request",
            "X-Dalton-Caller-Token": raw_caller_token,
        }
        req_body = {
            "operation": operation,
            "arguments": {k: v for k, v in arguments.items() if k not in {"route", "operation", "timeout"}},
            "timeout_s": total_timeout,
        }
        async with self._http_client_factory(timeout=total_timeout, trust_env=False) as client:
            resp = await asyncio.wait_for(
                client.post(url, json=req_body, headers=headers),
                timeout=_remaining_or_timeout(deadline_mono),
            )
        try:
            parsed = resp.json()
        except ValueError:
            fail = _gcal_failure("invalid_response", "invalid_response", "后端财报日历门控返回了非 JSON 响应。", "上游不可用")
            if operation == "health_check":
                fail["data"] = {"calendar_ok": False}
            return fail, ""
        if resp.status_code >= 400 or not isinstance(parsed, dict):
            detail = parsed.get("detail") if isinstance(parsed, dict) else None
            code = "not_authorized" if resp.status_code in (401, 403) else "upstream_error"
            msg = "后端财报日历门控拒绝了请求。"
            if isinstance(detail, dict):
                code = str(detail.get("code") or code)
                msg = str(detail.get("message") or msg)
            elif isinstance(detail, str) and detail.strip():
                msg = detail.strip()
            category = (
                "参数错误"
                if resp.status_code == 400
                else ("权限或额度" if resp.status_code in (401, 403) else "上游不可用")
            )
            fail = _gcal_failure(code, code, msg, category)
            if operation == "health_check":
                fail["data"] = {"calendar_ok": False}
            return fail, ""
        payload = parsed.get("payload")
        cal_id = str(parsed.get("calendar_id") or "").strip()
        if not isinstance(payload, dict):
            fail = _gcal_failure("invalid_response", "invalid_response", "后端财报日历门控缺少 payload。", "上游不可用")
            if operation == "health_check":
                fail["data"] = {"calendar_ok": False}
            return fail, cal_id
        return payload, cal_id

    # --- Internal admin callbacks (`/internal/tracker-calendar/*`) ---

    async def _resolve_host_gws_account(self, timeout_s: float = 15.0) -> str | None:
        if self._gws_runner is None and not self.gws_bin.is_file():
            return None
        bin_path = str(self.gws_bin)
        deadline_mono = time.monotonic() + max(0.5, float(timeout_s))
        try:
            rc, out_b, _err_b = await self._exec_gws([bin_path, "auth", "status"], deadline_mono)
            if rc == 0:
                acct = _extract_gws_account_from_dict(_parse_json_output(out_b.decode("utf-8", errors="replace")))
                if acct:
                    return acct
        except Exception:
            pass
        try:
            rc2, out_b2, _err_b2 = await self._exec_gws(
                [bin_path, "calendar", "calendars", "get", "--params", _gcal_json({"calendarId": "primary"})],
                deadline_mono,
            )
            if rc2 == 0:
                parsed2 = _parse_json_output(out_b2.decode("utf-8", errors="replace"))
                if isinstance(parsed2, dict) and isinstance(parsed2.get("id"), str) and parsed2["id"].strip():
                    return parsed2["id"].strip()
        except Exception:
            pass
        return None

    async def handle_tracker_calendar_runtime_info(self) -> tuple[int, dict[str, Any]]:
        """`GET /internal/tracker-calendar/runtime-info` (admin token + FUND_AUTOMATIONS gated)."""
        host_gws_account = await self._resolve_host_gws_account()
        return 200, {
            "ok": True,
            "gcal_backend": self._gcal_backend_mode(),
            "calendar_id": self._calendar_id(),
            "host_gws_account": host_gws_account,
            "gws_bin_exists": self.gws_bin.is_file() or self._gws_runner is not None,
            "research_home": str(self.data_root),
        }

    async def handle_tracker_calendar_legacy_gws(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """`POST /internal/tracker-calendar/legacy-gws` (admin token + FUND_AUTOMATIONS gated)."""
        operation = str(body.get("operation") or "").strip()
        if operation not in _GCAL_LEGACY_ADMIN_OPS:
            return 400, {"ok": False, "error": "Unsupported tracker calendar operation."}
        raw_args = body.get("arguments")
        arguments = dict(raw_args) if isinstance(raw_args, dict) else {}
        try:
            timeout_s = min(max(float(body.get("timeout_s", 25.0)), 0.05), 30.0)
        except (TypeError, ValueError):
            timeout_s = 25.0
        deadline_mono = time.monotonic() + timeout_s
        try:
            payload = await self._run_gcal_local(
                operation,
                arguments,
                deadline_mono,
                allow_admin_ops=True,
            )
        except asyncio.TimeoutError:
            payload = _gcal_failure("timeout", "timeout", _GCAL_HINT_TIMEOUT, "上游不可用")
            if operation == "health_check":
                payload["data"] = {"calendar_ok": False, "backend": "legacy_gws"}
        except OSError:
            payload = _gcal_failure("source_missing", "source_missing", _GCAL_HINT_MISSING, "上游不可用")
            if operation == "health_check":
                payload["data"] = {"calendar_ok": False, "backend": "legacy_gws"}
        except Exception as exc:
            payload = _gcal_failure("error", "error", _GCAL_HINT_UPSTREAM, "上游不可用", error=type(exc).__name__)
            if operation == "health_check":
                payload["data"] = {"calendar_ok": False, "backend": "legacy_gws"}
        return 200, {"payload": payload, "calendar_id": self._calendar_id()}

    def register_internal_routes(self, registry: ConnectorRegistry) -> None:
        registry.register_internal_route(
            "GET",
            "tracker-calendar/runtime-info",
            CapabilityId.FUND_AUTOMATIONS,
            self.handle_tracker_calendar_runtime_info,
        )
        registry.register_internal_route(
            "POST",
            "tracker-calendar/legacy-gws",
            CapabilityId.FUND_AUTOMATIONS,
            self.handle_tracker_calendar_legacy_gws,
        )

    def empty_result(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Return a no-results payload matching real ``OfficeConnector`` shapes."""
        name = str(tool_name or "").strip().lower()
        if name == "research":
            name = str(arguments.get("route") or "").strip().lower()
        op = str(arguments.get("operation") or "").strip().lower()
        now_iso = datetime.now(timezone.utc).isoformat()
        if name == "tmeet":
            data: Any = (
                {"records": [], "record_count": 0, "truncated": False, "pages_scanned": 0}
                if op == "record_search"
                else None
            )
            return {
                "ok": True,
                "status": "empty",
                "results": [],
                "result_count": 0,
                "data": data,
                "warnings": [],
                "retrieved_at": now_iso,
            }
        if name == "gcal":
            data = {"events": [], "event_count": 0} if op in ("", "list_events") else None
            return {
                "ok": True,
                "status": "empty",
                "results": [],
                "result_count": 0,
                "data": data,
                "warnings": [],
                "retrieved_at": now_iso,
            }
        return {
            "ok": True,
            "status": "empty",
            "results": [],
            "result_count": 0,
            "data": None,
            "warnings": [],
            "retrieved_at": now_iso,
        }

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        active_caps: frozenset[CapabilityId],
        caller_key: str = "anonymous",
    ) -> dict[str, Any]:
        if CapabilityId.FUND_AUTOMATIONS not in active_caps:
            return {
                "ok": False,
                "status": "capability_disabled",
                "error_code": "capability_disabled",
                "http_status": 403,
                "error": "Capability 'fund_automations' is disabled.",
            }
        name = str(tool_name or "").strip().lower()
        if name == "research":
            name = str(arguments.get("route") or "").strip().lower()
        try:
            if name == "tmeet":
                t_s = _resolve_timeout_s(arguments, default_s=120.0, max_s=180.0)
                return await self._run_tmeet(arguments, time.monotonic() + t_s)
            if name == "gcal":
                op = str(arguments.get("operation") or "list_events").strip() or "list_events"
                t_s = _resolve_timeout_s(arguments, default_s=90.0, max_s=120.0)
                deadline_mono = time.monotonic() + t_s
                cal_id = self._calendar_id()
                mode = self._gcal_backend_mode()
                try:
                    if mode == "legacy_gws":
                        payload = await self._run_gcal_local(op, arguments, deadline_mono)
                    elif mode == "official_mcp":
                        hdrs = CURRENT_CALLER_HEADERS.get() or {}
                        raw_tok = str(hdrs.get("x-dalton-caller-token") or "").strip()
                        if not raw_tok:
                            payload = _gcal_failure(
                                "invalid_caller_token",
                                "invalid_caller_token",
                                "官方日历通道需要有效的调用者身份令牌。",
                                "权限或额度",
                            )
                            if op == "health_check":
                                payload["data"] = {"calendar_ok": False}
                        else:
                            payload, returned_cal_id = await self._gcal_forward_to_backend(
                                op, arguments, deadline_mono, raw_tok
                            )
                            if returned_cal_id:
                                cal_id = returned_cal_id
                    else:
                        payload = _gcal_failure(
                            "invalid_gcal_backend",
                            "invalid_gcal_backend",
                            "DALTON_GCAL_BACKEND 配置无效。",
                            "上游不可用",
                        )
                        if op == "health_check":
                            payload["data"] = {"calendar_ok": False}
                except asyncio.TimeoutError:
                    payload = _gcal_failure("timeout", "timeout", _GCAL_HINT_TIMEOUT, "上游不可用")
                    if op == "health_check":
                        payload["data"] = {"calendar_ok": False}
                except OSError:
                    payload = _gcal_failure("source_missing", "source_missing", _GCAL_HINT_MISSING, "上游不可用")
                    if op == "health_check":
                        payload["data"] = {"calendar_ok": False}
                except Exception as exc:
                    payload = _gcal_failure(
                        "error",
                        "error",
                        _GCAL_HINT_UPSTREAM,
                        "上游不可用",
                        error=type(exc).__name__,
                    )
                    if op == "health_check":
                        payload["data"] = {"calendar_ok": False}
                redacted = _gcal_redact(payload, cal_id)
                return redacted if isinstance(redacted, dict) else payload
        except asyncio.TimeoutError:
            return {"ok": False, "status": "timeout", "error_code": "timeout", "error": f"office/{name} timed out"}
        except Exception as exc:
            return {"ok": False, "status": "error", "error_code": "error", "error": type(exc).__name__}
        return {"ok": False, "status": "invalid_arguments", "error_code": "invalid_arguments", "error": f"Unknown office tool: {tool_name}"}


__all__ = [
    "OfficeConnector",
    "_GCAL_MARKER",
    "_GCAL_OLD_MARKERS",
    "_GCAL_TRACKER_SUMMARY_RE",
    "_gcal_is_tracker",
    "_gcal_with_marker",
]
