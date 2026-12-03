"""Commercial Estimates host connector (`/mcp/estimates`: sell-side consensus & implied_model snapshot).

Excluded from Standalone Core releases. Migrates `finance(route="estimates", operation="consensus")`
from `researchdata_bridge.py` / `data_gateway.py`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import math
import os
from pathlib import Path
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

DEFAULT_ESTIMATES_TIMEOUT_S = 240.0
ExecRunner = Callable[[list[str], float], Awaitable[tuple[int, bytes, bytes]]]


def _resolve_timeout_s(arguments: dict[str, Any]) -> float:
    raw_t = arguments.get("timeout")
    eff = (
        min(DEFAULT_ESTIMATES_TIMEOUT_S, max(0.05, float(raw_t)))
        if isinstance(raw_t, (int, float)) and not isinstance(raw_t, bool)
        else DEFAULT_ESTIMATES_TIMEOUT_S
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


async def _reap_proc(proc: asyncio.subprocess.Process) -> None:
    await _legacy_shared.terminate_and_reap_process(proc, term_timeout_s=2.0)


class EstimatesConnector:
    """Host-side Estimates connector (`/mcp/estimates`, `dalton_estimates`)."""

    route_id = "estimates"
    server_name = "dalton_estimates"
    required_capabilities = (CapabilityId.ESTIMATES,)
    require_all_capabilities = True
    external_readable = True
    label_zh = "一致预期（Estimates）"
    label_en = "Consensus Estimates"
    description_zh = "营收、盈利等市场一致预期快照。"
    description_en = "Market consensus revenue and earnings estimate snapshots."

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
        self.script_path = self.code_root / "scripts" / "consensus_estimates.sh"
        self._runner = runner
        self._inflight: int = 0

    @property
    def inflight(self) -> int:
        return self._inflight

    def list_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "consensus",
                "description": "Fetch sell-side consensus estimates (EPS/revenue/targets/implied_model snapshot).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "ticker": {"type": "string", "description": "US or HK ticker (e.g. META, NVDA, 9999.HK)"},
                        "params": {
                            "type": "object",
                            "description": "Optional shares_bn (> 0) and tax (0 <= tax < 1) overrides for implied_model",
                        },
                        "timeout": {"type": "integer", "minimum": 1, "maximum": 240},
                    },
                    "required": ["ticker"],
                },
            }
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
        if CapabilityId.ESTIMATES not in active_caps:
            return {
                "ok": False,
                "status": "capability_disabled",
                "error_code": "capability_disabled",
                "http_status": 403,
                "error": "Capability 'estimates' is disabled.",
            }
        op = str(tool_name or "consensus").strip().lower()
        if op == "finance":
            op = str(arguments.get("operation") or "consensus").strip().lower()
        if op not in ("consensus", "estimates", "estimate", "get"):
            return {"ok": False, "status": "invalid_arguments", "error": f"Unknown estimates tool: {tool_name}"}

        ticker = str(arguments.get("ticker") or "").strip()
        if not ticker:
            return {"ok": False, "status": "invalid_arguments", "error": "estimates consensus requires ticker"}

        raw_params = arguments.get("params")
        extra: dict[str, Any] = dict(raw_params) if isinstance(raw_params, dict) else {}
        for k in ("shares_bn", "tax"):
            if k in arguments and arguments[k] is not None and k not in extra:
                extra[k] = arguments[k]
        unknown = set(extra) - {"shares_bn", "tax"}
        if unknown:
            return {
                "ok": False,
                "status": "invalid_arguments",
                "error_code": "unknown_parameters",
                "error": f"estimates params 仅支持 shares_bn 和 tax (got {sorted(unknown)})",
            }
        cmd = ["bash", str(self.script_path), "--ticker", ticker]
        for key, value in extra.items():
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or not (float(value) > 0 if key == "shares_bn" else 0.0 <= float(value) < 1.0)
            ):
                return {
                    "ok": False,
                    "status": "invalid_arguments",
                    "error": "shares_bn 须为正数，tax 须为 0<=tax<1",
                }
            cmd.append(f"--{key.replace('_', '-')}={value}")

        timeout_s = _resolve_timeout_s(arguments)
        deadline_mono = time.monotonic() + timeout_s
        try:
            rc, out_b, _err_b = await self._exec(cmd, deadline_mono)
        except asyncio.TimeoutError:
            return {"ok": False, "status": "timeout", "error_code": "timeout", "error": f"estimates timed out after {timeout_s:.1f}s"}
        except OSError as exc:
            return {"ok": False, "status": "source_missing", "error_code": "source_missing", "error": f"estimates script unavailable ({type(exc).__name__})"}

        out = _legacy_shared.normalize_financial_script_output(
            rc,
            out_b,
            route="estimates",
            operation="consensus",
            ticker=ticker,
        )
        if not out.get("ok"):
            return out
        out["_sources"] = [
            {
                "document_id": f"estimates:{ticker.upper()}",
                "identifier": f"estimates:{ticker.upper()}",
                "route": "estimates",
                "source_type": "data_api",
                "identity": "street_estimate",
                "detail": "street_estimate",
                "publisher": "Consensus Estimates",
                "provider": "dalton_estimates:consensus",
                "title": f"{ticker.upper()} consensus estimates",
                "private": True,
            }
        ]
        return out


__all__ = ["EstimatesConnector"]
