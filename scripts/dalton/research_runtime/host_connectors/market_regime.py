"""Commercial Market Regime host connector (`/mcp/market-regime`: `snapshot`, `us_topbottom`, `crowding`, `cn_leverage`).

Excluded from Standalone Core releases. Migrates `macro(route="market-regime")`
from `researchdata_bridge.py` (`:13998-14335`) with identical JSON/CSV reading,
staleness checks, path scrubbing, and response schemas.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import date, datetime
import json
import os
from pathlib import Path
import re
from typing import Any
from zoneinfo import ZoneInfo

from scripts.dalton.research_runtime import legacy_shared as _legacy_shared
from scripts.dalton.research_runtime.market_calendar import (
    latest_us_trading_day as _latest_us_trading_day,
    prev_cn_trading_day as _prev_cn_trading_day,
)
from src.dalton.capabilities import CapabilityId
from src.dalton.research_host.auth import CURRENT_CALLER_HEADERS

DEFAULT_MARKET_REGIME_TIMEOUT_S = 30.0
MARKET_REGIME_OPERATIONS: tuple[str, ...] = ("snapshot", "us_topbottom", "crowding", "cn_leverage")
CN_LEVERAGE_KEY_COLUMNS: tuple[str, ...] = (
    "date",
    "unwind_pressure_score",
    "unwind_direction",
    "regime",
    "gross_leverage_score",
    "neutral_crowding_score",
    "crowding_score",
)
_LOCAL_PATH_RE = re.compile(r"/(?:Users|private|opt|tmp|var)/[^\s,;:\"')\]>]+")


def _scrub_local_paths(text: Any) -> str:
    if text is None:
        return ""
    return _LOCAL_PATH_RE.sub("<local>", str(text)).strip()


def _resolve_timeout_s(arguments: dict[str, Any], default_s: float = DEFAULT_MARKET_REGIME_TIMEOUT_S) -> float:
    raw_t = arguments.get("timeout")
    eff = min(default_s, max(0.05, float(raw_t))) if isinstance(raw_t, (int, float)) and not isinstance(raw_t, bool) else default_s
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


def _parse_csv_scalar(val: Any) -> Any:
    if val is None:
        return None
    text = str(val).strip()
    if not text:
        return None
    try:
        if "." in text:
            return float(text)
        return int(text)
    except ValueError:
        return text


class MarketRegimeConnector:
    """Host-side Market Regime connector (`/mcp/market-regime`, `dalton_market_regime`)."""

    route_id = "market-regime"
    server_name = "dalton_market_regime"
    required_capabilities = (CapabilityId.DATA_JOBS,)
    require_all_capabilities = True
    external_readable = True
    label_zh = "市场状态与拥挤度"
    label_en = "Market Regime & Crowding"
    description_zh = "大盘过热/超卖、拥挤度与杠杆率快照。"
    description_en = "Market breadth, crowding, and leverage regime indicators."

    def __init__(
        self,
        *,
        data_root: Path | str,
        environ: Mapping[str, str] | None = None,
        reference_date_fn: Callable[[], date] | None = None,
    ) -> None:
        self.data_root = Path(data_root).expanduser().resolve()
        env = os.environ if environ is None else environ
        self.sentiment_signals_json = Path(
            str(
                env.get("DALTON_SENTIMENT_SIGNALS_JSON")
                or env.get("DALTON_MARKET_REGIME_SIGNALS_JSON")
                or (self.data_root / "research-outputs" / "sentiment-dashboard" / "signals.json")
            )
        ).expanduser()
        self.index_crowding_json = Path(
            str(
                env.get("DALTON_INDEX_CROWDING_JSON")
                or env.get("DALTON_MARKET_REGIME_CROWDING_JSON")
                or (self.data_root / "research-outputs" / "index-crowding" / "official-all.json")
            )
        ).expanduser()
        self.cn_leverage_status_json = Path(
            str(
                env.get("DALTON_CN_LEVERAGE_STATUS_JSON")
                or env.get("DALTON_MARKET_REGIME_LEVERAGE_STATUS_JSON")
                or (self.data_root / "state" / "cn-leverage" / "pipeline_status.json")
            )
        ).expanduser()
        self.cn_leverage_unwind_csv = Path(
            str(
                env.get("DALTON_CN_LEVERAGE_UNWIND_CSV")
                or env.get("DALTON_MARKET_REGIME_UNWIND_CSV")
                or (self.data_root / "state" / "cn-leverage" / "quant_unwind_signals.csv")
            )
        ).expanduser()
        self._reference_date_fn = reference_date_fn or (
            lambda: max(date.today(), datetime.now(ZoneInfo("Asia/Shanghai")).date())
        )
        self._file_cache: dict[str, tuple[int, int, Any]] = {}

    def list_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "snapshot",
                "description": "Read US/CN/HK/Asia market-regime sentiment snapshot.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "us_topbottom",
                "description": "Read detailed US top/bottom market-regime frameworks.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "crowding",
                "description": "Read A-share index crowding rankings (supports top 1-30, order high|low, category, query).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "top": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
                        "order": {"type": "string", "enum": ["high", "low"], "default": "high"},
                        "category": {"type": "string"},
                        "query": {"type": "string"},
                        "params": {"type": "object"},
                    },
                },
            },
            {
                "name": "cn_leverage",
                "description": "Read A-share margin/leverage pipeline status and recent quant unwind signals.",
                "inputSchema": {"type": "object", "properties": {}},
            },
        ]

    def _read_cached_json_sync(
        self,
        path: Path,
        *,
        strip_crowding_history: bool = False,
    ) -> tuple[str, dict[str, Any] | None, str | None]:
        if not path.is_file():
            return "source_missing", None, f"Missing source file: {path.name}"
        try:
            st = path.stat()
        except OSError as exc:
            return "source_missing", None, type(exc).__name__
        key = f"{path}:{strip_crowding_history}"
        cached = self._file_cache.get(key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return "ok", cached[2], None
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return "invalid_source", None, f"Invalid JSON in {path.name}: {type(exc).__name__}"
        if not isinstance(parsed, dict):
            return "invalid_source", None, f"Expected JSON object in {path.name}"
        if strip_crowding_history and isinstance(parsed.get("rows"), list):
            parsed = dict(parsed)
            parsed["rows"] = [
                {k: v for k, v in r.items() if k != "history_1y"} if isinstance(r, dict) else r
                for r in parsed["rows"]
            ]
        self._file_cache[key] = (st.st_mtime_ns, st.st_size, parsed)
        return "ok", parsed, None

    def _read_cached_csv_sync(self, path: Path) -> tuple[str, list[dict[str, str]] | None, str | None]:
        return _legacy_shared.read_market_regime_csv_sync(path, file_cache=self._file_cache)

    def _build_sync(self, op: str, arguments: dict[str, Any]) -> dict[str, Any]:
        params = dict(arguments.get("params") or {}) if isinstance(arguments.get("params"), dict) else {}
        if op not in MARKET_REGIME_OPERATIONS:
            return {
                "ok": False,
                "status": "invalid_source",
                "route": "market-regime",
                "operation": op,
                "error": f"Unsupported market-regime operation '{op}'",
            }
        ref_date = self._reference_date_fn()
        latest_us_td = _latest_us_trading_day(ref_date).isoformat()
        latest_cn_td_m1 = _prev_cn_trading_day(ref_date, 1).isoformat()

        if op in ("snapshot", "us_topbottom"):
            status, data, err = self._read_cached_json_sync(self.sentiment_signals_json)
            if status != "ok" or data is None:
                return {"ok": False, "status": status, "route": "market-regime", "operation": op, "error": err or status}
            if data.get("ok") is False:
                return {"ok": False, "status": "invalid_source", "route": "market-regime", "operation": op, "error": "signals.json reported ok=false"}
            us_market = data.get("us_market")
            topbottom = us_market.get("topbottom") if isinstance(us_market, dict) else None
            top_fw = topbottom.get("top_framework") if isinstance(topbottom, dict) else None
            bot_fw = topbottom.get("bottom_framework") if isinstance(topbottom, dict) else None
            if not isinstance(top_fw, dict) or not isinstance(bot_fw, dict):
                return {"ok": False, "status": "invalid_source", "route": "market-regime", "operation": op, "error": "Malformed signals.json: missing us_market.topbottom frameworks"}
            sig_date = str(data.get("date") or "").strip()[:10]
            as_of_dict = dict(data.get("as_of") or {}) if isinstance(data.get("as_of"), dict) else {}
            raw_warnings = data.get("warnings")
            warnings = [_scrub_local_paths(w) for w in raw_warnings if str(w).strip()] if isinstance(raw_warnings, list) else []
            us_stale = not sig_date or sig_date < latest_us_td
            if us_stale:
                warnings.append(f"signals.json date ({sig_date or 'missing'}) is earlier than latest US trading day ({latest_us_td})")

            if op == "snapshot":
                cn_crowding_as_of = str(as_of_dict.get("cn_crowding") or "").strip()[:10]
                cn_margin_as_of = str(as_of_dict.get("cn_margin") or "").strip()[:10]
                cn_stale = False
                if cn_crowding_as_of and cn_crowding_as_of < latest_cn_td_m1:
                    cn_stale = True
                    warnings.append(f"cn_crowding as_of ({cn_crowding_as_of}) is earlier than latest A-share trading day minus 1 ({latest_cn_td_m1})")
                if cn_margin_as_of and cn_margin_as_of < latest_cn_td_m1:
                    cn_stale = True
                    warnings.append(f"cn_margin as_of ({cn_margin_as_of}) is earlier than latest A-share trading day minus 1 ({latest_cn_td_m1})")
                mom = us_market.get("momentum") if isinstance(us_market.get("momentum"), dict) else {}
                ndx_spw = us_market.get("ndx_spw") if isinstance(us_market.get("ndx_spw"), dict) else {}
                cn_a = data.get("cn_a") if isinstance(data.get("cn_a"), dict) else {}
                hk = data.get("hk") if isinstance(data.get("hk"), dict) else {}
                asia = data.get("asia") if isinstance(data.get("asia"), dict) else {}
                snap: dict[str, Any] = {
                    "ok": True,
                    "status": "ok",
                    "route": "market-regime",
                    "operation": "snapshot",
                    "date": sig_date,
                    "as_of": as_of_dict,
                    "stale": us_stale,
                    "us_topbottom": {
                        "top_framework": {k: top_fw.get(k) for k in ("stage", "active", "summary", "window_remaining_td")},
                        "bottom_framework": {k: bot_fw.get(k) for k in ("stage", "active", "summary", "window_remaining_td")},
                    },
                    "put_hedge": top_fw.get("put_hedge"),
                    "momentum": {"reading": mom.get("reading"), "gscbhmom": mom.get("gscbhmom")},
                    "cn_a": {"reading": cn_a.get("reading"), "margin_rsi14": cn_a.get("margin_rsi14"), "stale": cn_stale},
                    "hk": {"reading": hk.get("reading"), "ah_rsi30": hk.get("ah_rsi30")},
                    "asia": {"reading": asia.get("reading")},
                    "warnings": warnings,
                }
                if ndx_spw.get("rsi14") is not None:
                    snap["ndx_spw"] = {"rsi14": ndx_spw.get("rsi14")}
                res = snap
            else:
                def _strip(fw: dict[str, Any]) -> dict[str, Any]:
                    return {
                        k: v for k, v in fw.items()
                        if k not in ("cycles", "signals", "history", "rows", "series")
                        and (k == "warnings" or not isinstance(v, list))
                    }
                res = {
                    "ok": True,
                    "status": "ok",
                    "route": "market-regime",
                    "operation": "us_topbottom",
                    "date": sig_date,
                    "generated_at": data.get("generated_at"),
                    "as_of": as_of_dict,
                    "stale": us_stale,
                    "top_framework": _strip(top_fw),
                    "bottom_framework": _strip(bot_fw),
                    "warnings": warnings,
                }
        elif op == "crowding":
            status, data, err = self._read_cached_json_sync(self.index_crowding_json, strip_crowding_history=True)
            if status != "ok" or data is None:
                return {"ok": False, "status": status, "route": "market-regime", "operation": "crowding", "error": err or status}
            raw_rows = data.get("rows")
            if data.get("ok") is False or not isinstance(raw_rows, list):
                return {"ok": False, "status": "invalid_source", "route": "market-regime", "operation": "crowding", "error": "Malformed official-all.json: missing rows list"}
            trade_date = str(data.get("trade_date") or "").strip()[:10]
            warnings = []
            stale = not trade_date or trade_date < latest_cn_td_m1
            if stale:
                warnings.append(f"crowding trade_date ({trade_date or 'missing'}) is earlier than latest A-share trading day minus 1 ({latest_cn_td_m1})")
            raw_top = arguments.get("top") if arguments.get("top") is not None else params.get("top", arguments.get("limit", params.get("limit")))
            try:
                top_n = max(1, min(int(raw_top), 30)) if raw_top is not None and not isinstance(raw_top, bool) else 10
            except (TypeError, ValueError):
                top_n = 10
            order = "low" if str(arguments.get("order") or params.get("order") or "high").strip().lower() == "low" else "high"
            cat_f = str(arguments.get("category") or params.get("category") or "").strip()
            q_f = str(arguments.get("query") or params.get("query") or "").strip()
            filtered: list[dict[str, Any]] = []
            for r in raw_rows:
                if not isinstance(r, dict):
                    continue
                clean_r = {k: v for k, v in r.items() if k != "history_1y"}
                if cat_f and cat_f.lower() not in f"{clean_r.get('category') or ''} {clean_r.get('category_code') or ''}".lower():
                    continue
                if q_f and q_f.lower() not in f"{clean_r.get('index_name') or ''} {clean_r.get('index_code') or ''}".lower():
                    continue
                filtered.append(clean_r)

            def _sk(item: dict[str, Any]) -> float:
                try:
                    return float(item["crowding_percentile"]) if item.get("crowding_percentile") is not None else (-1e9 if order == "high" else 1e9)
                except (TypeError, ValueError):
                    return -1e9 if order == "high" else 1e9

            filtered.sort(key=_sk, reverse=(order == "high"))
            sel = filtered[:top_n]
            res = {
                "ok": True,
                "status": "ok",
                "route": "market-regime",
                "operation": "crowding",
                "trade_date": trade_date,
                "as_of": trade_date,
                "stale": stale,
                "order": order,
                "top": top_n,
                "category": cat_f or None,
                "query": q_f or None,
                "index_count": data.get("index_count", len(raw_rows)),
                "matched_count": len(filtered),
                "count": len(sel),
                "rows": sel,
                "warnings": warnings,
            }
        else:
            # cn_leverage
            p_status, pipe_data, p_err = self._read_cached_json_sync(self.cn_leverage_status_json)
            if p_status != "ok" or pipe_data is None:
                return {"ok": False, "status": p_status, "route": "market-regime", "operation": "cn_leverage", "error": p_err or p_status}
            if not pipe_data or not all(isinstance(v, dict) and "status" in v for v in pipe_data.values()):
                return {"ok": False, "status": "invalid_source", "route": "market-regime", "operation": "cn_leverage", "error": "Malformed pipeline_status.json"}
            c_status, csv_rows, c_err = self._read_cached_csv_sync(self.cn_leverage_unwind_csv)
            if c_status != "ok" or csv_rows is None:
                return {"ok": False, "status": c_status, "route": "market-regime", "operation": "cn_leverage", "error": c_err or c_status}
            unwind_rows: list[dict[str, Any]] = []
            for r in csv_rows[-5:]:
                item = {col: _parse_csv_scalar(r[col]) for col in CN_LEVERAGE_KEY_COLUMNS if col in r}
                if len(item) <= 1 and len(r) > 1:
                    for k, v in list(r.items())[:6]:
                        item[k] = _parse_csv_scalar(v)
                unwind_rows.append(item)
            latest_date = str(unwind_rows[-1].get("date") or "").strip()[:10] if unwind_rows else ""
            warnings = []
            stale = not latest_date or latest_date < latest_cn_td_m1
            if stale:
                warnings.append(f"cn_leverage unwind date ({latest_date or 'missing'}) is earlier than latest A-share trading day minus 1 ({latest_cn_td_m1})")
            pipeline_rows = []
            for p_name, p_info in pipe_data.items():
                if not isinstance(p_info, dict):
                    continue
                st_val = str(p_info.get("status") or "").strip()
                pipeline_rows.append({"name": str(p_name), "status": st_val, "updated": p_info.get("updated")})
                if st_val.lower() not in ("completed", "ok", "success", ""):
                    det = _scrub_local_paths(p_info.get("detail") or "")
                    warnings.append(f"pipeline {p_name} status={st_val}" + (f": {det}" if det else ""))
            res = {
                "ok": True,
                "status": "ok",
                "route": "market-regime",
                "operation": "cn_leverage",
                "date": latest_date,
                "as_of": latest_date,
                "stale": stale,
                "pipeline_status": pipeline_rows,
                "latest_unwind": unwind_rows,
                "warnings": warnings,
            }

        res["_sources"] = [
            {
                "document_id": f"market-regime:{op}:{res.get('date') or res.get('trade_date') or 'latest'}",
                "identifier": f"market-regime:{op}",
                "route": "market-regime",
                "source_type": "data_api",
                "identity": "derived",
                "detail": f"market_regime_{op}",
                "publisher": "Dalton Market Regime",
                "provider": f"dalton_market_regime:{op}",
                "title": f"Market Regime {op}",
                "as_of": str(res.get("date") or res.get("trade_date") or "")[:10],
                "private": True,
            }
        ]
        return res

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        active_caps: frozenset[CapabilityId],
        caller_key: str = "anonymous",
    ) -> dict[str, Any]:
        if CapabilityId.DATA_JOBS not in active_caps:
            return {
                "ok": False,
                "status": "capability_disabled",
                "error_code": "capability_disabled",
                "http_status": 403,
                "error": "Capability 'data_jobs' is disabled.",
            }
        op = str(tool_name or "snapshot").strip().lower()
        if op == "macro":
            op = str(arguments.get("operation") or "snapshot").strip().lower()
        alias = {
            "us-topbottom": "us_topbottom",
            "topbottom": "us_topbottom",
            "cn-leverage": "cn_leverage",
            "leverage": "cn_leverage",
        }
        op = alias.get(op, op)
        timeout_s = _resolve_timeout_s(arguments)
        try:
            return await asyncio.wait_for(asyncio.to_thread(self._build_sync, op, arguments), timeout=timeout_s)
        except asyncio.TimeoutError:
            return {
                "ok": False,
                "status": "timeout",
                "error_code": "timeout",
                "route": "market-regime",
                "operation": op,
                "error": f"market-regime/{op} timed out after {timeout_s:.1f}s",
            }


__all__ = ["MARKET_REGIME_OPERATIONS", "MarketRegimeConnector"]
