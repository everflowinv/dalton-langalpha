"""Commercial CN/HK host connector (`/mcp/cnhk`: `filings`, `ask`, `quote`).

Excluded from Standalone Core releases. Migrates `finance(route="cn-hk")` from
`researchdata_bridge.py` / `data_gateway.py` preserving ticker normalization,
`deadline_at`/`deadline_s` bounding, and pagination metadata.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

from scripts.dalton import bridge_subprocess_env
from src.dalton.capabilities import CapabilityId
from src.dalton.research_host.auth import CURRENT_CALLER_HEADERS

_RUNTIME_DIR = str(Path(__file__).resolve().parent.parent)
if _RUNTIME_DIR not in sys.path:
    sys.path.insert(0, _RUNTIME_DIR)

import legacy_shared as _legacy_shared  # noqa: E402

DEFAULT_CNHK_TIMEOUT_S = 240.0
CN_HK_SINGLE_DAY_DEFAULT_MAX_PAGES = 5
CN_HK_MAX_PAGES_LIMIT = 20
CN_HK_MAX_START_PAGE = 200
CN_HK_MAX_DEADLINE_S = 600.0
_HK_DOT_RE = re.compile(r"^0*(\d{1,5})\.HK$", re.IGNORECASE)
_CN_DOT_RE = re.compile(r"^(\d{6})\.(SH|SZ|SS)$", re.IGNORECASE)

ExecRunner = Callable[[list[str], float], Awaitable[tuple[int, bytes, bytes]]]


def _resolve_timeout_s(arguments: dict[str, Any]) -> float:
    raw_t = arguments.get("timeout")
    eff = (
        min(DEFAULT_CNHK_TIMEOUT_S, max(0.05, float(raw_t)))
        if isinstance(raw_t, (int, float)) and not isinstance(raw_t, bool)
        else DEFAULT_CNHK_TIMEOUT_S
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


def normalize_cnhk_ticker(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    m_hk = _HK_DOT_RE.fullmatch(text)
    if m_hk:
        return m_hk.group(1).zfill(5)
    m_cn = _CN_DOT_RE.fullmatch(text)
    if m_cn:
        return m_cn.group(1)
    return text


async def _reap_proc(proc: asyncio.subprocess.Process) -> None:
    await _legacy_shared.terminate_and_reap_process(proc, term_timeout_s=2.0)


class CnHkConnector:
    """Host-side CN/HK connector (`/mcp/cnhk`, `dalton_cnhk`)."""

    route_id = "cnhk"
    server_name = "dalton_cnhk"
    required_capabilities = (CapabilityId.CN_HK,)
    require_all_capabilities = True
    external_readable = True
    label_zh = "港 A 股财务公告"
    label_en = "CN / HK Filings & Financials"
    description_zh = "A 股与港股法定公告、财务及估值查询。"
    description_en = "Mainland China and Hong Kong statutory filings, financials, and valuation queries."

    def __init__(
        self,
        *,
        code_root: Path | str | None = None,
        runner: ExecRunner | None = None,
    ) -> None:
        self.code_root = (
            Path(code_root).expanduser().resolve()
            if code_root is not None
            else Path(__file__).resolve().parent.parent.resolve()
        )
        self.script_path = self.code_root / "skills" / "cn-hk-findata" / "run.sh"
        self._runner = runner
        self._inflight: int = 0

    @property
    def inflight(self) -> int:
        return self._inflight

    def list_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "filings",
                "description": "Query CN/HK exchange filings (CNINFO / HKEXnews) by 5-digit HK or 6-digit A-share ticker.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "ticker": {"type": "string"},
                        "start": {"type": "string"},
                        "end": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10},
                        "params": {"type": "object", "description": "Optional max_pages, start_page, deadline_at, deadline_s"},
                        "timeout": {"type": "integer", "minimum": 1, "maximum": 240},
                    },
                    "required": ["ticker", "start", "end"],
                },
            },
            {
                "name": "ask",
                "description": "Natural language CN/HK financial data query via AkShare.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "ticker": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                        "timeout": {"type": "integer", "minimum": 1, "maximum": 240},
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "quote",
                "description": "Fallback current quote for 5-digit HK or 6-digit A-share ticker (AkShare -> Tencent -> Sina).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "ticker": {"type": "string"},
                        "timeout": {"type": "integer", "minimum": 1, "maximum": 240},
                    },
                    "required": ["ticker"],
                },
            },
        ]

    async def _exec(self, cmd: list[str], deadline_mono: float) -> tuple[int, bytes, bytes]:
        rem = deadline_mono - time.monotonic()
        if rem <= 0:
            raise asyncio.TimeoutError()
        self._inflight += 1
        try:
            if self._runner is not None:
                return await asyncio.wait_for(self._runner(cmd, rem), timeout=rem)
            env = bridge_subprocess_env.build_nonarchive_subprocess_env(
                os.environ,
                drop_keys=(
                    "DALTON_RESEARCH_HOST_TOKEN",
                    "DALTON_RESEARCH_HOST_ADMIN_TOKEN",
                    "DALTON_RESEARCH_TOKEN",
                ),
            )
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
                rem_wait = deadline_mono - time.monotonic()
                if rem_wait <= 0:
                    raise asyncio.TimeoutError()
                out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=rem_wait)
            except BaseException:
                await _reap_proc(proc)
                raise
            return (proc.returncode if isinstance(proc.returncode, int) else 1), out_b or b"", err_b or b""
        finally:
            self._inflight = max(0, self._inflight - 1)

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        active_caps: frozenset[CapabilityId],
        caller_key: str = "anonymous",
    ) -> dict[str, Any]:
        if CapabilityId.CN_HK not in active_caps:
            return {
                "ok": False,
                "status": "capability_disabled",
                "error_code": "capability_disabled",
                "http_status": 403,
                "error": "Capability 'cn_hk' is disabled.",
            }
        op = str(tool_name or "filings").strip().lower()
        if op == "finance":
            op = str(arguments.get("operation") or "filings").strip().lower()
        alias = {
            "price": "quote",
            "list-filings": "filings",
            "list_filings": "filings",
            "list": "filings",
            "qa": "ask",
            "query": "ask",
            "search": "ask",
        }
        op = alias.get(op, op)
        if op not in ("filings", "ask", "quote"):
            return {"ok": False, "status": "invalid_arguments", "error": f"Unknown cn-hk tool: {tool_name}"}

        base_cmd = ["bash", str(self.script_path), "--json"]
        eff_timeout = _resolve_timeout_s(arguments)
        limit = max(1, min(100, int(arguments.get("limit") or 10)))
        extra = dict(arguments.get("params") or {}) if isinstance(arguments.get("params"), dict) else {}

        ticker = normalize_cnhk_ticker(arguments.get("ticker"))
        if op == "filings":
            start = str(arguments.get("start") or "").strip()
            end = str(arguments.get("end") or "").strip()
            if not ticker or not start or not end:
                return {"ok": False, "status": "invalid_arguments", "error": "cn-hk filings requires ticker, start, end"}
            allowed = {"max_pages", "start_page", "deadline_at", "deadline_s"}
            if set(extra) - allowed:
                return {"ok": False, "status": "invalid_arguments", "error": f"cn-hk filings params only supports {sorted(allowed)}"}
            max_pages = extra.get("max_pages")
            if max_pages is None:
                max_pages = CN_HK_SINGLE_DAY_DEFAULT_MAX_PAGES if start == end else max(1, (limit + 29) // 30)
            elif type(max_pages) is not int or not 1 <= max_pages <= CN_HK_MAX_PAGES_LIMIT:
                return {"ok": False, "status": "invalid_arguments", "error": "max_pages must be int 1-20"}
            start_page = extra.get("start_page") or 1
            if type(start_page) is not int or not 1 <= start_page <= CN_HK_MAX_START_PAGE:
                return {"ok": False, "status": "invalid_arguments", "error": "start_page must be int 1-200"}
            cmd = base_cmd + [
                "--ticker", ticker,
                "--list-filings",
                "--date-from", start,
                "--date-to", end,
                "--limit", str(limit),
                "--max-pages", str(max_pages),
            ]
            if start_page > 1:
                cmd += ["--start-page", str(start_page)]
            if extra.get("deadline_at") is not None:
                d_at = float(extra["deadline_at"])
                if not math.isfinite(d_at) or not 0 < d_at < 1e11:
                    return {"ok": False, "status": "invalid_arguments", "error": "invalid deadline_at"}
                eff_at = min(d_at, time.time() + eff_timeout)
                cmd += ["--deadline-at", f"{eff_at:.3f}"]
                eff_timeout = min(eff_timeout, max(1.0, (eff_at - time.time()) + 5.0))
            elif extra.get("deadline_s") is not None:
                d_s = float(extra["deadline_s"])
                if not math.isfinite(d_s) or not 0 < d_s <= CN_HK_MAX_DEADLINE_S:
                    return {"ok": False, "status": "invalid_arguments", "error": "invalid deadline_s"}
                eff_d = min(d_s, eff_timeout)
                cmd += ["--deadline-s", f"{eff_d:g}"]
                eff_timeout = min(eff_timeout, max(1.0, eff_d + 5.0))
        elif op == "quote":
            if not re.fullmatch(r"\d{5,6}", ticker):
                return {"ok": False, "status": "invalid_arguments", "error": "cn-hk quote requires 5-digit HK or 6-digit A-share ticker"}
            cmd = base_cmd + ["--fallback-quote", ticker]
        else:
            # ask
            q_parts = [str(arguments.get("query") or "").strip()]
            if ticker and ticker not in q_parts[0]:
                q_parts.insert(0, ticker)
            query_str = " ".join(p for p in q_parts if p).strip()
            if not query_str:
                return {"ok": False, "status": "invalid_arguments", "error": "cn-hk ask requires query"}
            cmd = base_cmd + ["--backend", "akshare", "--ask", query_str, "--max-rows", str(limit)]

        deadline_mono = time.monotonic() + eff_timeout
        try:
            rc, out_b, _err_b = await self._exec(cmd, deadline_mono)
        except asyncio.TimeoutError:
            return {"ok": False, "status": "timeout", "error_code": "timeout", "error": f"cn-hk/{op} timed out after {eff_timeout:.1f}s"}
        except OSError as exc:
            return {"ok": False, "status": "source_missing", "error_code": "source_missing", "error": f"cn-hk script unavailable ({type(exc).__name__})"}

        out = _legacy_shared.normalize_financial_script_output(
            rc,
            out_b,
            route="cn-hk",
            operation=op,
            ticker=ticker,
        )
        if not out.get("ok"):
            return out
        out["_sources"] = [
            {
                "document_id": f"cnhk:{op}:{ticker or 'query'}",
                "identifier": f"cnhk:{op}:{ticker or 'query'}",
                "route": "cn-hk",
                "source_type": "sec_filing" if op == "filings" else "market_data",
                "identity": "filing" if op == "filings" else "official_data",
                "detail": f"cn_hk_{op}",
                "publisher": "CN/HK FinData",
                "provider": f"dalton_cnhk:{op}",
                "title": f"cn-hk {op} {ticker or ''}".strip(),
                "private": True,
            }
        ]
        return out


__all__ = ["CnHkConnector", "normalize_cnhk_ticker"]
