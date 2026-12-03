"""Commercial Community host connector (`/mcp/community`: `xueqiu`, `employee`, `last30days`, `x-timeline`).

Excluded from Standalone Core releases. Migrates `community(...)` from `researchdata_bridge.py`
with per-route semaphores, per-route internal timeouts (`xueqiu` 60s, `employee` 120s,
`x-timeline` 60s, `last30days` 600s), single-deadline enforcement, process-group reaping
before inflight release, legacy bridge env filtering, and strict error redaction.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import inspect
import json
import logging
import os
from pathlib import Path
import re
import sys
import time
import uuid
from typing import Any
from urllib.parse import urlparse

from src.dalton.capabilities import CapabilityId
from src.dalton.research_host.auth import CURRENT_CALLER_HEADERS

_RUNTIME_DIR = str(Path(__file__).resolve().parent.parent)
if _RUNTIME_DIR not in sys.path:
    sys.path.insert(0, _RUNTIME_DIR)

import legacy_shared as _legacy_shared  # noqa: E402

logger = logging.getLogger("dalton-research-host.community")

COMMUNITY_ROUTE_TIMEOUTS: dict[str, float] = {
    "xueqiu": 60.0,
    "employee": 120.0,
    "x-timeline": 60.0,
    "last30days": 600.0,
}

_XUEQIU_OPS = frozenset({"posts", "post", "comments", "search", "user"})
_EMPLOYEE_OPS = frozenset({"blind", "summary", "indeed", "glassdoor"})
_X_TIMELINE_OPS = frozenset({"tweets", "tweet", "thread", "search"})
_TICKER_RE = re.compile(r"^[A-Za-z0-9.\-]{1,32}$")
_COMPANY_RE = re.compile(r"^[A-Za-z0-9 .,&'()/_+\-\u4e00-\u9fff]{1,120}$")
_POST_ID_RE = re.compile(r"^\d{1,32}$")
_TWEET_ID_RE = re.compile(r"^\d{1,30}$")
_YMD_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_X_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,30}$")

_UPSTREAM_GENERIC_COMMUNITY_PARAMS = frozenset({"timeout", "caller_id", "request_id", "mode"})

_EXTRA_STRIPPED_SECRET_KEYS: tuple[str, ...] = (
    "DALTON_RESEARCH_HOST_TOKEN",
    "DALTON_RESEARCH_HOST_ADMIN_TOKEN",
    "DALTON_RESEARCH_TOKEN",
    "DALTON_RESEARCH_ADMIN_TOKEN",
    "GUIDEPOINT_CLIENT_SECRET",
    "GUIDEPOINT_ACCESS_TOKEN",
    "GUIDEPOINT_REFRESH_TOKEN",
    "ALPHAENGINE_API_KEY",
    "ALPHAENGINE_TOKEN",
    "DALTON_GCAL_CALENDAR_ID",
)

ExecRunner = Callable[..., Awaitable[tuple[int, bytes, bytes]]]


async def _reap_proc(proc: asyncio.subprocess.Process) -> None:
    await _legacy_shared.terminate_and_reap_process(proc, term_timeout_s=2.0)


def _is_domain(raw_url: str, allowed_suffixes: tuple[str, ...]) -> bool:
    try:
        parsed = urlparse(raw_url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme in ("http", "https") and any(
        host == suf or host.endswith(f".{suf}") for suf in allowed_suffixes
    )


def _extract_handle(raw: str) -> str:
    text = str(raw or "").strip()
    if text.startswith("http://") or text.startswith("https://"):
        parsed = urlparse(text)
        parts = [p for p in parsed.path.split("/") if p]
        if parts:
            text = parts[0]
    cleaned = text.lstrip("@").strip()
    if not cleaned or not _X_HANDLE_RE.fullmatch(cleaned):
        return ""
    return cleaned


def _validate_int_range(
    raw: Any,
    *,
    field_name: str,
    min_val: int,
    max_val: int,
    default: int,
) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{field_name} must be an integer between {min_val} and {max_val}")
    if raw < min_val or raw > max_val:
        raise ValueError(f"{field_name} must be between {min_val} and {max_val}")
    return raw


def _resolve_deadline_timeout_s(arguments: dict[str, Any], route: str) -> float:
    max_route_t = COMMUNITY_ROUTE_TIMEOUTS[route]
    raw_t = arguments.get("timeout")
    eff = (
        min(max_route_t, max(0.05, float(raw_t)))
        if isinstance(raw_t, (int, float)) and not isinstance(raw_t, bool)
        else max_route_t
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


class CommunityConnector:
    """Host-side Community connector (`/mcp/community`, `dalton_community`)."""

    route_id = "community"
    server_name = "dalton_community"
    required_capabilities = (CapabilityId.COMMUNITY_SOURCES,)
    require_all_capabilities = True
    external_readable = True
    label_zh = "社区与舆情来源"
    label_en = "Community & Sentiment Sources"
    description_zh = "雪球、员工评价、社交平台及跨社区讨论检索。"
    description_en = "Community discussion and sentiment search across social and investor forums."

    def __init__(
        self,
        *,
        data_root: Path | str,
        code_root: Path | str | None = None,
        environ: Mapping[str, str] | None = None,
        runner: ExecRunner | None = None,
        env_file: Path | str | None = None,
    ) -> None:
        self.data_root = Path(data_root).expanduser().resolve()
        self.code_root = (
            Path(code_root).expanduser().resolve()
            if code_root is not None
            else Path(__file__).resolve().parent.parent.resolve()
        )
        self._explicit_environ = dict(environ) if environ is not None else None
        env = os.environ if environ is None else environ
        self._env_file: Path | None = (
            Path(env_file).expanduser()
            if env_file is not None
            else (
                Path(str(env.get("DALTON_BRIDGE_ENV_FILE"))).expanduser()
                if str(env.get("DALTON_BRIDGE_ENV_FILE") or "").strip()
                else None
            )
        )
        self.python_bin: str = str(env.get("DALTON_COMMUNITY_PYTHON") or sys.executable).strip() or sys.executable
        # Reuse legacy bridge's default script path (`<code_root>/scripts/xueqiu_posts.py`).
        self.xueqiu_script = Path(
            str(env.get("DALTON_XUEQIU_SCRIPT") or (self.code_root / "scripts" / "xueqiu_posts.py"))
        ).expanduser().resolve()
        self.employee_python = Path(
            str(env.get("DALTON_EMPLOYEE_PYTHON") or (self.data_root / "venvs" / "employee-reviews" / "bin" / "python"))
        ).expanduser()
        self.employee_script = Path(
            str(
                env.get("DALTON_EMPLOYEE_CLI_SCRIPT")
                or env.get("DALTON_EMPLOYEE_SCRIPT")
                or (self.code_root / "skills" / "employee-reviews" / "scripts" / "employee_reviews_cli.py")
            )
        ).expanduser()
        default_l30 = Path(
            str(env.get("DALTON_LAST30DAYS_ENGINE_DIR") or "~/.local/share/last30days/3.27.2-openclaw-argon-20261013")
        ).expanduser()
        self.last30days_python = Path(
            str(env.get("DALTON_LAST30DAYS_PYTHON") or (default_l30 / "venv" / "bin" / "python"))
        ).expanduser()
        self.last30days_script = Path(
            str(
                env.get("DALTON_LAST30DAYS_CLI_SCRIPT")
                or env.get("DALTON_LAST30DAYS_SCRIPT")
                or (default_l30 / "scripts" / "last30days.py")
            )
        ).expanduser()
        self.xreach_bin = _legacy_shared.resolve_node_tool_bin(
            "xreach",
            env_var="DALTON_XREACH_BIN",
            research_home=self.data_root,
            environ=env,
        )
        self.cache_dir = self.data_root / "cache"
        self._runner = runner
        self._route_sems: dict[str, asyncio.Semaphore] = {
            "xueqiu": asyncio.Semaphore(2),
            "employee": asyncio.Semaphore(2),
            "x-timeline": asyncio.Semaphore(2),
            "last30days": asyncio.Semaphore(1),
        }
        self._inflight: int = 0

    @property
    def inflight(self) -> int:
        return self._inflight

    def _base_env_source(self) -> Mapping[str, str]:
        return self._explicit_environ if self._explicit_environ is not None else os.environ

    def _private_cred_files(self, base_env: Mapping[str, str]) -> tuple[Path, ...]:
        files: list[Path] = []
        if isinstance(self._env_file, Path):
            files.append(self._env_file)
        for cand in _legacy_shared.default_private_cred_files(base_env):
            if cand not in files:
                files.append(cand)
        return tuple(files)

    def _build_subprocess_env(self, route: str) -> dict[str, str]:
        """Reuse legacy bridge's env filtering, injecting only credentials required by `route`."""
        base_env = self._base_env_source()
        return _legacy_shared.build_community_subprocess_env(
            base_env,
            allow_firecrawl=(route == "employee"),
            env_files=self._private_cred_files(base_env),
            extra_drop_keys=_EXTRA_STRIPPED_SECRET_KEYS,
            strip_host_prefixes=True,
        )

    def _xreach_proxy_args(self, subproc_env: Mapping[str, str]) -> list[str]:
        proxy = ""
        for key in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY"):
            val = str(subproc_env.get(key) or "").strip()
            if val:
                proxy = val
                break
        if not proxy:
            return []
        try:
            parsed = urlparse(proxy)
        except ValueError:
            return []
        if parsed.username or parsed.password:
            logger.warning("community/x-timeline skipped proxy arg with embedded userinfo")
            return []
        return ["--proxy", proxy]

    def list_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "xueqiu",
                "description": "Xueqiu investor community (`posts`, `post`, `comments`, `search`, `user`).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "operation": {"type": "string", "enum": sorted(_XUEQIU_OPS), "default": "posts"},
                        "ticker": {"type": "string"},
                        "url": {"type": "string"},
                        "post_id": {"type": "string"},
                        "query": {"type": "string"},
                        "pages": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
                        "timeout": {"type": "integer", "minimum": 1, "maximum": 60},
                    },
                },
            },
            {
                "name": "employee",
                "description": "Employee reviews (`blind`, `summary`, `indeed`, `glassdoor`; `indeed`/`glassdoor` require `allow_paid=True`).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "operation": {"type": "string", "enum": sorted(_EMPLOYEE_OPS), "default": "blind"},
                        "company": {"type": "string"},
                        "url": {"type": "string"},
                        "pages": {"type": "integer", "minimum": 1, "maximum": 40},
                        "allow_paid": {"type": "boolean", "default": False},
                        "timeout": {"type": "integer", "minimum": 1, "maximum": 120},
                    },
                },
            },
            {
                "name": "last30days",
                "description": "Cross-community last-30-days topic synthesis (`search`).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "operation": {"type": "string", "enum": ["search"], "default": "search"},
                        "query": {"type": "string"},
                        "days": {"type": "integer", "minimum": 1, "maximum": 30, "default": 30},
                        "quick": {"type": "boolean", "default": False},
                        "plan": {"type": "object"},
                        "timeout": {"type": "integer", "minimum": 1, "maximum": 600},
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "x_timeline",
                "description": "X/Twitter timeline & thread reader via local xreach (`tweets`, `tweet`, `thread`, `search`; preserves oldest_fetched_at).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "operation": {"type": "string", "enum": sorted(_X_TIMELINE_OPS), "default": "tweets"},
                        "handle": {"type": "string"},
                        "url": {"type": "string"},
                        "tweet_id": {"type": "string"},
                        "query": {"type": "string"},
                        "since": {"type": "string"},
                        "until": {"type": "string"},
                        "count": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                        "include_replies": {"type": "boolean", "default": False},
                        "timeout": {"type": "integer", "minimum": 1, "maximum": 60},
                    },
                },
            },
        ]

    def _build_cmd(
        self,
        route: str,
        op: str,
        arguments: dict[str, Any],
        *,
        subproc_env: Mapping[str, str] | None = None,
        plan_file: Path | None = None,
    ) -> list[str]:
        clean_args = {
            k: v
            for k, v in arguments.items()
            if k not in _UPSTREAM_GENERIC_COMMUNITY_PARAMS and v is not None
        }
        if route == "xueqiu":
            allowed_keys = {"route", "operation", "ticker", "url", "post_id", "query", "pages"}
            extra = set(clean_args.keys()) - allowed_keys
            if extra:
                raise ValueError(f"Unsupported parameters for xueqiu: {sorted(extra)}")
            if op not in _XUEQIU_OPS:
                raise ValueError(f"Unsupported xueqiu operation '{op}'")
            if op == "posts":
                for forbidden in ("url", "post_id", "query"):
                    if clean_args.get(forbidden) is not None:
                        raise ValueError(f"Parameter '{forbidden}' is not allowed for xueqiu posts")
                raw_ticker = clean_args.get("ticker")
                if not isinstance(raw_ticker, str):
                    raise ValueError("xueqiu posts requires ticker")
                ticker = raw_ticker.strip()
                if not ticker or ticker.startswith("-") or not _TICKER_RE.fullmatch(ticker):
                    raise ValueError("ticker format is invalid")
                pages = _validate_int_range(clean_args.get("pages"), field_name="pages", min_val=1, max_val=3, default=1)
                return [self.python_bin, str(self.xueqiu_script), "--json", "posts", ticker, "--pages", str(pages)]
            if op == "post":
                for forbidden in ("ticker", "post_id", "query", "pages"):
                    if clean_args.get(forbidden) is not None:
                        raise ValueError(f"Parameter '{forbidden}' is not allowed for xueqiu post")
                url = str(clean_args.get("url") or "").strip()
                if not _is_domain(url, ("xueqiu.com",)):
                    raise ValueError("xueqiu post url must be on xueqiu.com")
                return [self.python_bin, str(self.xueqiu_script), "--json", "post", url]
            if op == "comments":
                for forbidden in ("ticker", "url", "query"):
                    if clean_args.get(forbidden) is not None:
                        raise ValueError(f"Parameter '{forbidden}' is not allowed for xueqiu comments")
                raw_pid = clean_args.get("post_id")
                if not isinstance(raw_pid, str) or not _POST_ID_RE.fullmatch(raw_pid.strip()):
                    raise ValueError("xueqiu comments requires numeric post_id")
                pages = _validate_int_range(clean_args.get("pages"), field_name="pages", min_val=1, max_val=3, default=1)
                return [self.python_bin, str(self.xueqiu_script), "--json", "comments", raw_pid.strip(), "--pages", str(pages)]
            if op == "search":
                for forbidden in ("ticker", "url", "post_id"):
                    if clean_args.get(forbidden) is not None:
                        raise ValueError(f"Parameter '{forbidden}' is not allowed for xueqiu search")
                q = str(clean_args.get("query") or "").strip()
                if not q or len(q) > 200 or q.startswith("-"):
                    raise ValueError("xueqiu search requires non-empty query (<= 200 chars)")
                pages = _validate_int_range(clean_args.get("pages"), field_name="pages", min_val=1, max_val=3, default=1)
                return [self.python_bin, str(self.xueqiu_script), "search", q, "--pages", str(pages), "--json"]
            # op == "user"
            for forbidden in ("ticker", "post_id", "query"):
                if clean_args.get(forbidden) is not None:
                    raise ValueError(f"Parameter '{forbidden}' is not allowed for xueqiu user")
            url = str(clean_args.get("url") or "").strip()
            if not _is_domain(url, ("xueqiu.com",)):
                raise ValueError("xueqiu user url must be on xueqiu.com")
            pages = _validate_int_range(clean_args.get("pages"), field_name="pages", min_val=1, max_val=3, default=1)
            return [self.python_bin, str(self.xueqiu_script), "--json", "user", url, "--pages", str(pages)]

        if route == "employee":
            if op not in _EMPLOYEE_OPS:
                raise ValueError(f"Unsupported employee operation '{op}'")
            py = str(self.employee_python) if self.employee_python.is_file() else self.python_bin
            if op == "glassdoor":
                url = str(clean_args.get("url") or "").strip()
                if not _is_domain(url, ("glassdoor.com",)):
                    raise ValueError("employee glassdoor requires glassdoor.com url")
                return [py, str(self.employee_script), "glassdoor", "--url", url, "--json"]
            company = str(clean_args.get("company") or "").strip()
            if not company or company.startswith("-") or not _COMPANY_RE.fullmatch(company):
                raise ValueError(f"employee {op} requires valid company")
            max_p = 40 if op == "summary" else 3
            default_p = 40 if op == "summary" else 1
            pages = _validate_int_range(clean_args.get("pages"), field_name="pages", min_val=1, max_val=max_p, default=default_p)
            return [py, str(self.employee_script), op, "--company", company, "--pages", str(pages), "--json"]

        if route == "last30days":
            py = str(self.last30days_python) if self.last30days_python.is_file() else self.python_bin
            return _legacy_shared.build_last30days_cmd(
                clean_args,
                python_bin=py,
                script_path=self.last30days_script,
                cache_dir=self.cache_dir,
                plan_file=plan_file,
            )

        # x-timeline
        if op not in _X_TIMELINE_OPS:
            raise ValueError(f"Unsupported x-timeline operation '{op}'")
        count = _validate_int_range(
            clean_args.get("count") if clean_args.get("count") is not None else clean_args.get("limit"),
            field_name="count",
            min_val=1,
            max_val=100,
            default=20,
        )
        since = str(clean_args.get("since") or clean_args.get("start") or "").strip()
        until = str(clean_args.get("until") or clean_args.get("end") or "").strip()
        if since and not _YMD_RE.fullmatch(since):
            raise ValueError("since must be YYYY-MM-DD")
        if until and not _YMD_RE.fullmatch(until):
            raise ValueError("until must be YYYY-MM-DD")
        if since and until and since > until:
            raise ValueError("x-timeline since must not be after until")
        proxy_args = self._xreach_proxy_args(subproc_env or {})
        if op == "tweets":
            handle = _extract_handle(str(clean_args.get("handle") or ""))
            if not handle:
                raise ValueError("x-timeline tweets requires handle")
            cmd = [str(self.xreach_bin), "tweets", f"@{handle}", "-n", str(count)]
            if clean_args.get("include_replies") is True:
                cmd.append("--replies")
            cmd.append("--json")
            cmd.extend(proxy_args)
            return cmd
        if op in ("tweet", "thread"):
            target = str(clean_args.get("tweet_id") or clean_args.get("url") or "").strip()
            if not target:
                raise ValueError(f"x-timeline {op} requires url or tweet_id")
            if not target.startswith("http") and not _TWEET_ID_RE.fullmatch(target):
                raise ValueError("tweet_id must be numeric")
            cmd = [str(self.xreach_bin), op, target, "--json"]
            cmd.extend(proxy_args)
            return cmd
        q = str(clean_args.get("query") or "").strip()
        if not q or len(q) > 300:
            raise ValueError("x-timeline search requires query")
        windowed_query = q
        if since:
            windowed_query += f" since:{since}"
        if until:
            windowed_query += f" until:{until}"
        cmd = [str(self.xreach_bin), "search", windowed_query, "-n", str(count), "--json"]
        cmd.extend(proxy_args)
        return cmd

    async def _exec(
        self,
        route: str,
        cmd: list[str],
        timeout_s: float,
        *,
        env: dict[str, str],
    ) -> tuple[int, bytes, bytes]:
        if self._runner is not None:
            sig = inspect.signature(self._runner)
            params = list(sig.parameters.values())
            accepts_env = any(
                p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "env"
                for p in params
            )
            if accepts_env:
                return await self._runner(cmd, timeout_s, route, env=env)
            positional = [
                p for p in params
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            ]
            if len(positional) >= 4:
                return await self._runner(cmd, timeout_s, route, env)
            return await self._runner(cmd, timeout_s, route)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(self.code_root),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except BaseException:
            await _reap_proc(proc)
            raise
        return (proc.returncode if isinstance(proc.returncode, int) else 1), out_b or b"", err_b or b""

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        active_caps: frozenset[CapabilityId],
        caller_key: str = "anonymous",
    ) -> dict[str, Any]:
        if CapabilityId.COMMUNITY_SOURCES not in active_caps:
            return {
                "ok": False,
                "status": "capability_disabled",
                "error_code": "capability_disabled",
                "http_status": 403,
                "error": "Capability 'community_sources' is disabled.",
            }
        raw_name = str(tool_name or "").strip().lower()
        if raw_name == "community":
            route = str(arguments.get("route") or "").strip().lower()
        else:
            route = "x-timeline" if raw_name in ("x_timeline", "x-timeline") else raw_name
        if route not in COMMUNITY_ROUTE_TIMEOUTS:
            return {
                "ok": False,
                "status": "invalid_arguments",
                "error_code": "invalid_arguments",
                "error": f"Unknown community tool/route: {tool_name}",
            }

        default_op = {"xueqiu": "posts", "employee": "blind", "last30days": "search", "x-timeline": "tweets"}[route]
        op = str(arguments.get("operation") or default_op).strip().lower() or default_op

        if route == "employee" and op in ("indeed", "glassdoor") and arguments.get("allow_paid") is not True:
            return {
                "ok": False,
                "status": "paid_source_not_allowed",
                "error_code": "paid_source_not_allowed",
                "error": f"Employee operation '{op}' uses a paid source and requires allow_paid=True.",
            }

        plan_obj: dict[str, Any] | None = None
        if route == "last30days" and arguments.get("plan") is not None:
            try:
                plan_obj = _legacy_shared.validate_last30days_plan(arguments.get("plan"))
            except ValueError as exc:
                return {
                    "ok": False,
                    "status": "invalid_arguments",
                    "error_code": "invalid_arguments",
                    "error": str(exc),
                }

        subproc_env = self._build_subprocess_env(route)
        plan_file: Path | None = None
        try:
            if plan_obj is not None:
                cache_root = self.cache_dir.expanduser().resolve()
                if _legacy_shared.is_within_openclaw_tree(cache_root, Path("~/.openclaw").expanduser()):
                    return {
                        "ok": False,
                        "status": "invalid_arguments",
                        "error_code": "invalid_arguments",
                        "error": "Community cache_dir must not be inside ~/.openclaw",
                    }
                cache_root.mkdir(parents=True, exist_ok=True)
                plan_file = cache_root / f"last30days-plan-{uuid.uuid4().hex}.json"
                plan_file.write_text(json.dumps(plan_obj, ensure_ascii=False), encoding="utf-8")

            try:
                cmd = self._build_cmd(
                    route, op, arguments, subproc_env=subproc_env, plan_file=plan_file
                )
            except ValueError as exc:
                return {
                    "ok": False,
                    "status": "invalid_arguments",
                    "error_code": "invalid_arguments",
                    "error": str(exc),
                }

            eff_timeout = _resolve_deadline_timeout_s(arguments, route)
            sem = self._route_sems[route]
            deadline = time.monotonic() + eff_timeout
            self._inflight += 1
            try:
                rem_sem = deadline - time.monotonic()
                if rem_sem <= 0:
                    raise asyncio.TimeoutError()
                await asyncio.wait_for(sem.acquire(), timeout=rem_sem)
                try:
                    rem_run = deadline - time.monotonic()
                    if rem_run <= 0:
                        raise asyncio.TimeoutError()
                    rc, out_b, _err_b = await self._exec(route, cmd, rem_run, env=subproc_env)
                finally:
                    sem.release()
            except asyncio.TimeoutError:
                logger.warning("community timeout route=%s op=%s timeout_s=%.2f", route, op, eff_timeout)
                return {
                    "ok": False,
                    "status": "timeout",
                    "error_code": "timeout",
                    "error": f"community/{route} timed out after {eff_timeout:.1f}s",
                }
            except OSError as exc:
                logger.warning("community source_missing route=%s op=%s err_type=%s", route, op, type(exc).__name__)
                return {
                    "ok": False,
                    "status": "source_missing",
                    "error_code": "source_missing",
                    "error": f"community/{route} executable or script is unavailable ({type(exc).__name__})",
                }
            except Exception as exc:
                logger.warning("community internal_error route=%s op=%s err_type=%s", route, op, type(exc).__name__)
                return {
                    "ok": False,
                    "status": "error",
                    "error_code": "community_internal_error",
                    "error": f"community/{route} execution failed ({type(exc).__name__})",
                }
            finally:
                self._inflight = max(0, self._inflight - 1)
        finally:
            if plan_file is not None:
                try:
                    plan_file.unlink(missing_ok=True)
                except OSError:
                    pass

        if rc != 0:
            # Never return or log raw stderr (may contain cookies/tokens/URLs).
            logger.warning("community script_error route=%s op=%s exit_code=%s", route, op, rc)
            return {
                "ok": False,
                "status": "script_error",
                "error_code": "community_script_failed",
                "exit_code": rc,
                "error": f"community/{route} exited with code {rc}",
            }

        stdout_text = out_b.decode("utf-8", errors="replace").strip()
        parsed: Any = None
        if stdout_text:
            try:
                parsed = json.loads(stdout_text)
            except ValueError:
                for line in reversed(stdout_text.splitlines()):
                    s = line.strip()
                    if s.startswith("{") or s.startswith("["):
                        try:
                            parsed = json.loads(s)
                            break
                        except ValueError:
                            continue
        if not isinstance(parsed, (dict, list)):
            logger.warning("community invalid_output route=%s op=%s", route, op)
            return {
                "ok": False,
                "status": "invalid_output",
                "error_code": "invalid_output",
                "error": f"community/{route} output is not valid JSON",
            }

        if isinstance(parsed, dict) and parsed.get("ok") is False:
            # Return fixed error code & sanitized summary only; never leak upstream raw error objects/text.
            raw_status = str(parsed.get("status") or "upstream_error").strip().lower()
            safe_status = raw_status if raw_status in {
                "upstream_error",
                "rate_limited",
                "not_authorized",
                "not_found",
                "timeout",
                "empty",
                "error",
            } else "upstream_error"
            logger.warning("community upstream_error route=%s op=%s status=%s", route, op, safe_status)
            return {
                "ok": False,
                "status": safe_status,
                "error_code": "community_upstream_error",
                "route": route,
                "operation": op,
                "error": f"community/{route} upstream error ({safe_status})",
            }

        data_obj: dict[str, Any]
        if route == "x-timeline":
            x_count = _validate_int_range(
                arguments.get("count") if arguments.get("count") is not None else arguments.get("limit"),
                field_name="count",
                min_val=1,
                max_val=100,
                default=20,
            )
            x_since = str(arguments.get("since") or arguments.get("start") or "").strip()
            x_until = str(arguments.get("until") or arguments.get("end") or "").strip()
            data_obj = _legacy_shared.normalize_x_timeline_output(
                parsed,
                operation=op,
                count=x_count,
                since=x_since,
                until=x_until,
            )
        elif isinstance(parsed, list):
            data_obj = {"items": parsed, "returned": len(parsed)}
        else:
            data_obj = dict(parsed)

        return {
            "ok": True,
            "status": "ok",
            "route": route,
            "operation": op,
            "data": data_obj,
            "_sources": [
                {
                    "document_id": f"community:{route}:{op}",
                    "identifier": f"community:{route}:{op}",
                    "route": route,
                    "source_type": "research_doc",
                    "identity": "news",
                    "detail": f"community_{route}",
                    "publisher": route,
                    "provider": f"dalton_community:{route}",
                    "title": f"{route} {op}",
                    "private": True,
                }
            ],
        }


__all__ = ["COMMUNITY_ROUTE_TIMEOUTS", "CommunityConnector"]
