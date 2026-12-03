"""Read-only Bloomberg terminal export host connector (`/mcp/bbg`: `list_series`, `get_series`).

Excluded from Standalone Core releases. Reads `<DALTON_RESEARCH_HOME>/temp/bbg_data_latest.csv`
via the shared host-side paired-column parser (`bbg_csv.py`) without exposing host paths or
credentials to sandboxes.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import re
from typing import Any

from scripts.dalton.research_runtime import bbg_csv as _bbg_csv
from src.dalton.capabilities import CapabilityId

BBG_STALE_DAYS: int = int(_bbg_csv.BBG_STALE_DAYS)

_YMD_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DEFAULT_BBG_TIMEOUT_S = 30.0


def _parse_optional_ymd(raw: Any, field_name: str) -> tuple[str | None, str | None]:
    if raw is None:
        return None, None
    text = str(raw).strip()
    if not text:
        return None, None
    if not _YMD_RE.fullmatch(text):
        return None, f"{field_name} must be a valid YYYY-MM-DD date"
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return None, f"{field_name} must be a valid YYYY-MM-DD date"
    return parsed.isoformat(), None


def _normalize_str_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        cleaned = raw.strip()
        return [cleaned] if cleaned else []
    if isinstance(raw, Sequence):
        out: list[str] = []
        for item in raw:
            text = str(item or "").strip()
            if text:
                out.append(text)
        return out
    return []


def _make_list_source(as_of: str | None) -> dict[str, Any]:
    return {
        "document_id": f"bbg:list_series:{as_of or 'latest'}",
        "identifier": "bbg:list_series",
        "route": "bbg",
        "source_type": "market_data",
        "identity": "official_data",
        "detail": "bloomberg_terminal_export_readonly",
        "publisher": "Bloomberg（终端导出、只读）",
        "provider": "dalton_bbg:list_series",
        "title": "Bloomberg 终端导出序列清单（只读）",
        "as_of": as_of or "",
        "private": True,
    }


def _make_series_source(code: str, field: str, latest_date: str | None) -> dict[str, Any]:
    return {
        "document_id": f"bbg:{code}:{field}:{latest_date or 'latest'}",
        "identifier": f"bbg:{code}:{field}",
        "route": "bbg",
        "source_type": "market_data",
        "identity": "official_data",
        "detail": "bloomberg_terminal_export_readonly",
        "publisher": "Bloomberg（终端导出、只读）",
        "provider": "dalton_bbg:get_series",
        "title": f"{code} · {field}（彭博终端导出、只读）",
        "as_of": latest_date or "",
        "private": True,
    }


class BbgConnector:
    """Read-only host-side Bloomberg CSV connector (`/mcp/bbg`, `dalton_bbg`)."""

    route_id = "bbg"
    server_name = "dalton_bbg"
    required_capabilities = (CapabilityId.BBG,)
    require_all_capabilities = True
    external_readable = True
    label_zh = "彭博导出数据（BBG）"
    label_en = "Bloomberg Exports (BBG)"
    description_zh = "彭博终端导出指标只读查询。"
    description_en = "Read-only queries over exported Bloomberg terminal datasets."

    def __init__(
        self,
        *,
        data_root: Path | str,
        now_utc_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.data_root = Path(data_root).expanduser().resolve()
        # The daily BBG pull writes into the data-task workspace; deployments point the
        # connector at it with DALTON_BBG_CSV_PATH (falls back to the research home copy).
        override = (os.environ.get("DALTON_BBG_CSV_PATH") or "").strip()
        self.csv_path = (
            Path(override).expanduser()
            if override
            else self.data_root / "temp" / "bbg_data_latest.csv"
        )
        self._now_utc_fn = now_utc_fn or (lambda: datetime.now(timezone.utc))
        self._cache: tuple[int, int, list[Any]] | None = None

    def list_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "list_series",
                "description": (
                    "List all Bloomberg terminal-exported series (code, field, latest_date, count) "
                    "plus file updated_at and stale_days (read-only)."
                ),
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "get_series",
                "description": (
                    "Read Bloomberg terminal-exported paired (date, value) series (read-only). "
                    "Filter by codes, fields, start, end; set format='csv' for paired-column CSV."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "codes": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Security codes (e.g. ['GSPUCYDE Index'] or ['GSPUCYDE']). Omit for all.",
                        },
                        "fields": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Field names (e.g. ['Last Price', 'RSI 14D']). Omit for all.",
                        },
                        "start": {"type": "string", "description": "Inclusive start date (YYYY-MM-DD)."},
                        "end": {"type": "string", "description": "Inclusive end date (YYYY-MM-DD)."},
                        "format": {
                            "type": "string",
                            "enum": ["json", "csv"],
                            "default": "json",
                            "description": "Output format: 'json' (default) or 'csv'.",
                        },
                    },
                },
            },
        ]

    def _load_snapshot_sync(self) -> dict[str, Any]:
        """Read and cache parsed CSV series + freshness metadata without exposing host paths."""
        if not self.csv_path.is_file():
            return {
                "missing": True,
                "series": [],
                "updated_at": None,
                "as_of": None,
                "stale_days": None,
                "stale": True,
                "warnings": ["彭博数据文件不存在（bbg_data_latest.csv）"],
            }
        try:
            st = self.csv_path.stat()
        except OSError:
            return {
                "missing": True,
                "series": [],
                "updated_at": None,
                "as_of": None,
                "stale_days": None,
                "stale": True,
                "warnings": ["彭博数据文件不可读（bbg_data_latest.csv）"],
            }

        cached = self._cache
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            parsed = cached[2]
        else:
            try:
                parsed = _bbg_csv.parse_bbg_csv(self.csv_path)
            except Exception as exc:
                return {
                    "missing": False,
                    "parse_error": type(exc).__name__,
                    "series": [],
                    "updated_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    ),
                    "as_of": None,
                    "stale_days": None,
                    "stale": True,
                    "warnings": [f"彭博数据文件解析失败（{type(exc).__name__}）"],
                }
            self._cache = (st.st_mtime_ns, st.st_size, parsed)

        mtime_utc = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
        updated_at = mtime_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        latest_dates = [s.latest_date for s in parsed if s.latest_date]
        as_of = max(latest_dates) if latest_dates else None

        now_utc = self._now_utc_fn()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        else:
            now_utc = now_utc.astimezone(timezone.utc)
        file_age = max(timedelta(0), now_utc - mtime_utc)
        file_stale_days = file_age.days
        file_stale = file_age > timedelta(days=BBG_STALE_DAYS)
        data_stale_days = (
            max(0, (now_utc.date() - date.fromisoformat(as_of)).days) if as_of is not None else None
        )
        data_stale = data_stale_days is not None and data_stale_days > BBG_STALE_DAYS
        stale_days_val = max(d for d in (file_stale_days, data_stale_days) if d is not None)
        stale = file_stale or data_stale
        warnings: list[str] = []
        if stale:
            warnings.append(
                f"彭博数据已超过 {BBG_STALE_DAYS} 天未更新（文件更新：{updated_at}，最新观测：{as_of or '未知'}，落后 {stale_days_val} 天）"
            )
        return {
            "missing": False,
            "series": parsed,
            "updated_at": updated_at,
            "as_of": as_of,
            "stale_days": stale_days_val,
            "stale": stale,
            "warnings": warnings,
        }

    def _list_series_sync(self) -> dict[str, Any]:
        snap = self._load_snapshot_sync()
        items = [
            {
                "code": s.code,
                "field": s.field,
                "first_date": s.first_date,
                "latest_date": s.latest_date,
                "count": s.count,
                "has_data": s.count > 0,
                "status": "ok" if s.count > 0 else "no_data",
            }
            for s in snap["series"]
        ]
        available_count = sum(1 for s in snap["series"] if s.count > 0)
        warnings = list(snap["warnings"])
        if snap.get("missing"):
            status = "source_missing"
        elif snap.get("parse_error"):
            status = "invalid_source"
        elif available_count > 0:
            status = "ok"
        else:
            status = "unavailable"
            warnings.insert(
                0,
                "彭博数据文件所有序列均无有效观测值" if items else "彭博数据文件无可用序列",
            )
        return {
            "ok": True,
            "status": status,
            "route": "bbg",
            "operation": "list_series",
            "source_note": "彭博终端导出、只读",
            "updated_at": snap["updated_at"],
            "as_of": snap["as_of"],
            "stale_days": snap["stale_days"],
            "stale": snap["stale"],
            "series_count": len(items),
            "available_series_count": available_count,
            "series": items,
            "warnings": warnings,
            "_sources": [_make_list_source(snap["as_of"])],
        }

    def _get_series_sync(self, arguments: dict[str, Any]) -> dict[str, Any]:
        codes = _normalize_str_list(arguments.get("codes"))
        fields = _normalize_str_list(arguments.get("fields"))
        start, start_err = _parse_optional_ymd(arguments.get("start"), "start")
        if start_err:
            return {"ok": False, "status": "invalid_arguments", "route": "bbg", "operation": "get_series", "error": start_err}
        end, end_err = _parse_optional_ymd(arguments.get("end"), "end")
        if end_err:
            return {"ok": False, "status": "invalid_arguments", "route": "bbg", "operation": "get_series", "error": end_err}
        if start and end and start > end:
            return {
                "ok": False,
                "status": "invalid_arguments",
                "route": "bbg",
                "operation": "get_series",
                "error": "start date must be <= end date",
            }
        fmt = str(arguments.get("format") or "json").strip().lower()
        if fmt not in ("json", "csv"):
            return {
                "ok": False,
                "status": "invalid_arguments",
                "route": "bbg",
                "operation": "get_series",
                "error": f"Unsupported format '{fmt}'; expected 'json' or 'csv'",
            }

        snap = self._load_snapshot_sync()
        warnings = list(snap["warnings"])
        if snap.get("missing") or snap.get("parse_error"):
            res: dict[str, Any] = {
                "ok": True,
                "status": "source_missing" if snap.get("missing") else "invalid_source",
                "route": "bbg",
                "operation": "get_series",
                "source_note": "彭博终端导出、只读",
                "format": fmt,
                "updated_at": snap["updated_at"],
                "as_of": snap["as_of"],
                "stale_days": snap["stale_days"],
                "stale": snap["stale"],
                "series_count": 0,
                "series": [],
                "warnings": warnings,
                "_sources": [_make_list_source(snap["as_of"])],
            }
            if fmt == "csv":
                res["csv"] = ""
            return res

        matched: list[tuple[Any, list[tuple[str, float]]]] = []
        for s in snap["series"]:
            if not _bbg_csv.match_bbg_code(s.code, codes):
                continue
            if not _bbg_csv.match_bbg_field(s.field, fields):
                continue
            pts = s.filter_points(start=start, end=end)
            matched.append((s, pts))

        if not matched:
            warnings.append("未找到匹配的彭博序列")
            empty_res: dict[str, Any] = {
                "ok": True,
                "status": "empty",
                "route": "bbg",
                "operation": "get_series",
                "source_note": "彭博终端导出、只读",
                "format": fmt,
                "updated_at": snap["updated_at"],
                "as_of": snap["as_of"],
                "stale_days": snap["stale_days"],
                "stale": snap["stale"],
                "series_count": 0,
                "series": [],
                "warnings": warnings,
                "_sources": [_make_list_source(snap["as_of"])],
            }
            if fmt == "csv":
                empty_res["csv"] = ""
            return empty_res

        series_payload: list[dict[str, Any]] = []
        sources: list[dict[str, Any]] = []
        for s, pts in matched:
            latest_d = pts[-1][0] if pts else None
            first_d = pts[0][0] if pts else None
            entry: dict[str, Any] = {
                "code": s.code,
                "field": s.field,
                "first_date": first_d,
                "latest_date": latest_d,
                "count": len(pts),
            }
            if fmt == "json":
                entry["points"] = [{"date": d, "value": v} for d, v in pts]
            series_payload.append(entry)
            if len(sources) < 50:
                sources.append(_make_series_source(s.code, s.field, latest_d))

        out: dict[str, Any] = {
            "ok": True,
            "status": "ok",
            "route": "bbg",
            "operation": "get_series",
            "source_note": "彭博终端导出、只读",
            "format": fmt,
            "updated_at": snap["updated_at"],
            "as_of": snap["as_of"],
            "stale_days": snap["stale_days"],
            "stale": snap["stale"],
            "series_count": len(series_payload),
            "series": series_payload,
            "warnings": warnings,
            "_sources": sources,
        }
        if fmt == "csv":
            out["csv"] = _bbg_csv.format_bbg_series_csv(matched)
        return out

    def empty_result(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        _ = (tool_name, arguments)
        return {
            "ok": True,
            "status": "empty",
            "results": [],
            "result_count": 0,
            "series_count": 0,
            "series": [],
            "warnings": [],
            "retrieved_at": datetime.now(timezone.utc).isoformat(),
        }

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        active_caps: frozenset[CapabilityId],
        caller_key: str = "anonymous",
    ) -> dict[str, Any]:
        del caller_key
        if CapabilityId.BBG not in active_caps:
            return {
                "ok": False,
                "status": "capability_disabled",
                "error_code": "capability_disabled",
                "http_status": 403,
                "error": "Capability 'bbg' is disabled.",
            }
        op = str(tool_name or "").strip().lower()
        if op == "list_series":
            return await asyncio.wait_for(
                asyncio.to_thread(self._list_series_sync),
                timeout=DEFAULT_BBG_TIMEOUT_S,
            )
        if op == "get_series":
            return await asyncio.wait_for(
                asyncio.to_thread(self._get_series_sync, dict(arguments or {})),
                timeout=DEFAULT_BBG_TIMEOUT_S,
            )
        return {
            "ok": False,
            "status": "invalid_arguments",
            "route": "bbg",
            "error": f"Unknown bbg tool: {tool_name}",
        }


__all__ = ["BBG_STALE_DAYS", "BbgConnector"]
