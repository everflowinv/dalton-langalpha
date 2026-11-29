"""Server-side historical disclosure number verification for financial models (`check_model_numbers`).

Reads the candidate `.xlsx` workbook and `coord_map.json` from the workspace backend,
extracts newly written or modified historical actuals and cumulative-to-single-quarter
derived cells (or recent 3 FY + 8 quarters of core rows in build mode), and verifies
them directly against primary disclosure sources gated by ``src.dalton.capabilities``:

- Always available (Core + Everflow): workspace filings (JSON/Markdown/HTML/PDF/text),
  server ``provenance_records``, and public ``dalton_sec`` (SEC EDGAR XBRL company facts).
- Everflow optional: research host connectors (when ``RESEARCHDATA_BRIDGE`` / ``CN_HK``
  capability is enabled).

Unit scaling and cumulative-to-single-quarter arithmetic differences (``Q2 = H1 - Q1``,
``Q3 = 9M - H1``, ``Q4 = FY - 9M``) are always evaluated deterministically in Python.
When a disclosure source is unavailable or does not report a line item, the item is
recorded as ``MISSING_EVIDENCE`` (never ``FAIL``).

Writes ``<research_dir>/model_dump/model-audit.json`` and ``model-audit.md`` bound to
the live candidate ``model_sha256``.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any

import openpyxl
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool

from src.dalton.capabilities import (
    CapabilityId,
    has_capability,
    is_mcp_server_enabled_by_capability,
)
from src.dalton.profile import resolve_profile
from src.dalton.tools.knowledge_tools import _extract_run_identity
from src.tools.secretary._commands import InjectedToolCallId

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MODEL_SCRIPTS_DIR = _REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"

# Canonical metric aliases -> normalized metric key
_METRIC_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "total_revenue",
        (
            "total revenue",
            "total revenues",
            "total net revenues",
            "net revenues",
            "revenues",
            "revenue",
            "营业总收入",
            "总收入",
            "营业收入",
        ),
    ),
    (
        "cost_of_revenue",
        (
            "cost of revenue",
            "cost of revenues",
            "cost of sales",
            "营业成本",
            "收入成本",
        ),
    ),
    (
        "gross_profit",
        (
            "gross profit",
            "毛利",
            "毛利润",
        ),
    ),
    (
        "operating_income",
        (
            "operating income",
            "operating profit",
            "income from operations",
            "营业利润",
            "经营利润",
        ),
    ),
    (
        "net_income",
        (
            "net income attributable to ordinary shareholders",
            "net income attributable to common stockholders",
            "net income attributable to shareholders",
            "net income",
            "net profit",
            "归母净利润",
            "净利润",
        ),
    ),
    (
        "diluted_eps",
        (
            "diluted earnings per ads",
            "diluted epads",
            "epads",
            "diluted eps",
            "diluted earnings per share",
            "earnings per ads",
            "earnings per share",
            "稀释每股收益",
            "每股收益",
            "每ads收益",
        ),
    ),
    (
        "operating_cash_flow",
        (
            "net cash provided by operating activities",
            "operating cash flow",
            "cash flow from operations",
            "经营活动现金流净额",
            "经营现金流",
        ),
    ),
    (
        "cash_and_equivalents",
        (
            "cash and cash equivalents",
            "cash & cash equivalents",
            "现金及现金等价物",
            "期末现金",
        ),
    ),
)

# SEC US-GAAP / IFRS XBRL concept tags mapped to normalized metric keys
_XBRL_TAG_MAP: dict[str, tuple[str, ...]] = {
    "total_revenue": (
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
        "Revenue",
    ),
    "cost_of_revenue": (
        "CostOfRevenue",
        "CostOfGoodsAndServicesSold",
        "CostOfSales",
    ),
    "gross_profit": ("GrossProfit",),
    "operating_income": (
        "OperatingIncomeLoss",
        "ProfitLossFromOperatingActivities",
    ),
    "net_income": (
        "NetIncomeLoss",
        "ProfitLossAttributableToOwnersOfParent",
        "ProfitLoss",
    ),
    "diluted_eps": (
        "EarningsPerShareDiluted",
        "DilutedEarningsLossPerShare",
    ),
    "operating_cash_flow": (
        "NetCashProvidedByUsedInOperatingActivities",
        "CashFlowsFromUsedInOperatingActivities",
    ),
    "cash_and_equivalents": (
        "CashAndCashEquivalentsAtCarryingValue",
        "CashAndCashEquivalents",
    ),
}

_PERIOD_Q_RE = re.compile(
    r"^(?:(?P<q1>[1-4])Q(?P<y1>\d{2,4})|(?P<y2>\d{2,4})Q(?P<q2>[1-4])|Q(?P<q3>[1-4])\s*(?:FY)?(?P<y3>\d{2,4})|FY(?P<y4>\d{2,4})\s*Q(?P<q4>[1-4]))[AEF]?$",
    re.IGNORECASE,
)
_PERIOD_FY_RE = re.compile(
    r"^(?:FY\s*)?(?P<y>\d{2,4})[AEF]?$",
    re.IGNORECASE,
)
_PERIOD_CUM_RE = re.compile(
    r"^(?:(?P<kind1>H1|1H|6M|9M)\s*(?:FY)?(?P<y1>\d{2,4})|(?:FY)?(?P<y2>\d{2,4})\s*(?P<kind2>H1|1H|6M|9M))[AEF]?$",
    re.IGNORECASE,
)
_DERIVED_NOTE_RE = re.compile(
    r"(?:Q[234]\s*=\s*(?:H1|1H|6M|9M|FY)\s*[-−]\s*(?:Q1|H1|1H|6M|9M)|累计拆单季|衍生|derived|H1\s*[-−]\s*Q1|9M\s*[-−]\s*(?:H1|6M)|FY\s*[-−]\s*9M)",
    re.IGNORECASE,
)
_COORD_RE = re.compile(r"^\$?([A-Za-z]{1,3})\$?(\d+)$")
_UNIT_POWER_RATIOS: tuple[float, ...] = (
    1e6,
    1e-6,
    1e4,
    1e-4,
    1e3,
    1e-3,
    1e2,
    1e-2,
    10.0,
    0.1,
)


def _norm_rel(path: str) -> str:
    clean = str(path or "").strip().replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    return clean.lstrip("/")


def _normalize_metric_key(label: str) -> str:
    raw = re.sub(r"\s+", " ", str(label or "").strip().lower())
    # Strip trailing parentheticals like "(RMB MM)" for alias matching
    stripped = re.sub(r"\s*[\(（][^)）]*[\)）]\s*$", "", raw).strip()
    for candidate in (raw, stripped):
        for key, aliases in _METRIC_ALIASES:
            if candidate == key or candidate in aliases:
                return key
    for key, aliases in _METRIC_ALIASES:
        for alias in aliases:
            if len(alias) >= 4 and alias in raw:
                return key
    slug = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "_", stripped or raw).strip("_")
    return slug or "unknown"


def _expand_year(y_str: str) -> int:
    y = int(y_str)
    if y < 100:
        return 2000 + y
    return y


def _normalize_period(raw: Any) -> tuple[str, str, int | None, int | None]:
    """Return ``(normalized_code, kind, fy_year, quarter_or_cum_months)``.

    Kinds: ``quarter`` (``1Q26``), ``annual`` (``FY2025``), ``cumulative`` (``6M2025``/``9M2025``),
    or ``other``.
    """
    s = str(raw or "").strip()
    if not s:
        return "", "other", None, None
    s_clean = re.sub(r"\s+", "", s).upper()
    m_cum = _PERIOD_CUM_RE.match(s_clean)
    if m_cum:
        kind_raw = (m_cum.group("kind1") or m_cum.group("kind2") or "").upper()
        y = _expand_year(m_cum.group("y1") or m_cum.group("y2") or "0")
        months = 6 if kind_raw in ("H1", "1H", "6M") else 9
        return f"{months}M{y}", "cumulative", y, months
    m_q = _PERIOD_Q_RE.match(s_clean)
    if m_q:
        q_str = m_q.group("q1") or m_q.group("q2") or m_q.group("q3") or m_q.group("q4") or "0"
        y_str = m_q.group("y1") or m_q.group("y2") or m_q.group("y3") or m_q.group("y4") or "0"
        q = int(q_str)
        y = _expand_year(y_str)
        return f"{q}Q{y % 100:02d}", "quarter", y, q
    m_fy = _PERIOD_FY_RE.match(s_clean)
    if m_fy:
        y = _expand_year(m_fy.group("y"))
        if 1990 <= y <= 2100:
            return f"FY{y}", "annual", y, None
    return s_clean, "other", None, None


def _is_forecast_header(raw: Any) -> bool:
    s = str(raw or "").strip().upper()
    return bool(s) and (s.endswith("E") or s.endswith("F") or "EST" in s)


def _parse_unit_scale(unit_text: str | None, raw_scale: Any = None) -> float:
    if isinstance(raw_scale, (int, float)) and not isinstance(raw_scale, bool) and float(raw_scale) > 0:
        return float(raw_scale)
    txt = str(unit_text or "").strip().lower()
    if not txt:
        return 1.0
    if any(k in txt for k in ("billion", "bn", "十亿", "rmb b", "usd b", "$b")):
        return 1e9
    if any(k in txt for k in ("亿", "100m", "100 million")):
        return 1e8
    if any(k in txt for k in ("million", "mm", "mn", "百万", "rmb m", "usd m", "$m")):
        return 1e6
    if any(k in txt for k in ("thousand", "千元", "千美元", "'000", "000s", "in thousands", "rmb k", "usd k")):
        return 1e3
    return 1.0


def _is_per_share_metric(metric_key: str, label: str = "") -> bool:
    low = f"{metric_key} {label}".lower()
    return any(k in low for k in ("eps", "epads", "per share", "per ads", "每股", "每ads"))


def _is_ratio_metric(metric_key: str, label: str = "", num_fmt: str = "") -> bool:
    if "%" in str(num_fmt or ""):
        return True
    low = f"{metric_key} {label}".lower()
    return any(k in low for k in ("margin", "rate", "ratio", "yoy", "qoq", "growth", "增速", "利润率", "占比"))


def _unit_tolerance(model_unit_scale: float, expected_val: float, *, per_share: bool = False) -> float:
    if per_share:
        return max(0.02, 5e-3 * abs(expected_val))
    if model_unit_scale >= 1e9:
        base = 0.01
    elif model_unit_scale >= 1e8:
        base = 0.1
    elif model_unit_scale >= 1e6:
        base = 1.0
    elif model_unit_scale >= 1e3:
        base = 10.0
    else:
        base = 1.0
    return max(base, 2e-3 * abs(expected_val))


def _is_power_of_ten_mismatch(model_val: float, expected_val: float) -> float | None:
    if abs(model_val) <= 1e-9 or abs(expected_val) <= 1e-9:
        return None
    ratio = model_val / expected_val
    for target in _UNIT_POWER_RATIOS:
        if abs(ratio - target) / abs(target) <= 0.02:
            return target
    return None


def _col_letter_to_idx(col: str) -> int:
    idx = 0
    for ch in col.upper():
        if "A" <= ch <= "Z":
            idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx


def _parse_coord(coord: str) -> tuple[str, int] | None:
    m = _COORD_RE.match(str(coord or "").strip())
    if not m:
        return None
    return m.group(1).upper(), int(m.group(2))


async def _backend_read_bytes(backend: Any, rel_path: str) -> bytes | None:
    if backend is None:
        return None
    norm = _norm_rel(rel_path)
    if hasattr(backend, "aread_bytes"):
        for candidate in (rel_path, norm):
            try:
                raw = await backend.aread_bytes(candidate)
                if isinstance(raw, (bytes, bytearray)) and len(raw) > 0:
                    return bytes(raw)
            except Exception:
                continue
    ws_dir = getattr(backend, "workspace_dir", None)
    if isinstance(ws_dir, (str, Path)) and str(ws_dir).strip():
        local_p = Path(ws_dir) / norm
        if local_p.is_file():
            try:
                return local_p.read_bytes()
            except OSError:
                pass
    return None


async def _backend_read_text(backend: Any, rel_path: str) -> str | None:
    if backend is None:
        return None
    norm = _norm_rel(rel_path)
    if hasattr(backend, "aread_text"):
        for candidate in (rel_path, norm):
            try:
                txt = await backend.aread_text(candidate)
                if isinstance(txt, str):
                    return txt
            except Exception:
                continue
    raw = await _backend_read_bytes(backend, rel_path)
    if raw is not None:
        try:
            return raw.decode("utf-8", errors="replace")
        except Exception:
            return None
    return None


async def _backend_write_text(backend: Any, rel_path: str, text: str) -> None:
    if backend is None:
        raise RuntimeError("filesystem backend is unavailable")
    norm = _norm_rel(rel_path)
    if hasattr(backend, "awrite_text"):
        await backend.awrite_text(norm, text)
        return
    ws_dir = getattr(backend, "workspace_dir", None)
    if isinstance(ws_dir, (str, Path)) and str(ws_dir).strip():
        out_p = Path(ws_dir) / norm
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(text, encoding="utf-8")
        return
    raise RuntimeError("filesystem backend does not support writing text")


def _extract_model_historical_cells(
    xlsx_bytes: bytes,
    *,
    ticker: str,
    coord_map: dict[str, Any] | None = None,
    mode: str = "auto",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Extract target historical actual & derived-quarter cells from ``xlsx_bytes``."""
    wb_val = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True)
    wb_f = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
    try:
        tk = ticker.strip().upper()
        # Pick target company sheet(s)
        target_sheets: list[str] = []
        for sname in wb_val.sheetnames:
            low = sname.lower()
            if any(skip in low for skip in ("readme", "changelog", "change log", "consensus", "valuation", "sotp", "checks")):
                continue
            if tk and (f"- {tk.lower()}" in low or f"_{tk.lower()}" in low or low == tk.lower() or f"{tk.lower()} " in low):
                target_sheets.append(sname)
        if not target_sheets:
            for sname in wb_val.sheetnames:
                low = sname.lower()
                if low.startswith("model") or low in ("is", "income statement", "bs", "balance sheet", "cf", "cash flow"):
                    target_sheets.append(sname)
        if not target_sheets and wb_val.sheetnames:
            target_sheets = [wb_val.sheetnames[0]]

        cm = coord_map if isinstance(coord_map, dict) else {}
        cm_touched_by_sheet: dict[str, set[str]] = {}
        for key in ("rollover_actual_cells", "touched_cells"):
            raw_map = cm.get(key)
            if isinstance(raw_map, dict):
                for sh, cells in raw_map.items():
                    if isinstance(cells, list):
                        cm_touched_by_sheet.setdefault(str(sh), set()).update(
                            str(c).strip().upper() for c in cells if str(c).strip()
                        )
        cm_rollover_cols: dict[str, set[str]] = {}
        for key in ("rollover_actual_cols", "added_period_cols"):
            raw_map = cm.get(key)
            if isinstance(raw_map, dict):
                for sh, cols in raw_map.items():
                    if isinstance(cols, list):
                        cm_rollover_cols.setdefault(str(sh), set()).update(
                            str(c).strip().upper() for c in cols if str(c).strip()
                        )

        has_scoped_edits = any(cm_touched_by_sheet.values()) or any(cm_rollover_cols.values())
        eff_mode = mode if mode in ("build", "update") else ("update" if has_scoped_edits else "build")

        extracted: list[dict[str, Any]] = []
        workbook_meta: dict[str, Any] = {
            "target_sheets": target_sheets,
            "mode": eff_mode,
        }

        for sh in target_sheets:
            if sh not in wb_val.sheetnames:
                continue
            ws_v = wb_val[sh]
            ws_f = wb_f[sh]

            # Detect unit text in rows 1..3 cols 1..4
            unit_text = ""
            for r_u in range(1, min(4, ws_v.max_row + 1)):
                for c_u in range(1, min(5, ws_v.max_column + 1)):
                    v_u = ws_v.cell(r_u, c_u).value
                    if isinstance(v_u, str) and any(
                        tok in v_u.lower()
                        for tok in ("mm", "mn", "million", "billion", "thousand", "百万", "千元", "十亿", "亿元", "rmb", "usd", "hkd", "$")
                    ):
                        unit_text = v_u.strip()
                        break
                if unit_text:
                    break
            sheet_unit_scale = _parse_unit_scale(unit_text)

            # Detect period header row (row 1..6 with the most recognizable period headers)
            best_hdr_row = 1
            best_period_cols: dict[int, dict[str, Any]] = {}
            for r_h in range(1, min(7, ws_v.max_row + 1)):
                found_cols: dict[int, dict[str, Any]] = {}
                for c_h in range(2, ws_v.max_column + 1):
                    raw_h = ws_v.cell(r_h, c_h).value
                    if raw_h is None:
                        continue
                    norm_p, p_kind, p_fy, p_q = _normalize_period(raw_h)
                    if p_kind in ("quarter", "annual"):
                        col_l = openpyxl.utils.get_column_letter(c_h)
                        found_cols[c_h] = {
                            "col": col_l,
                            "col_idx": c_h,
                            "raw": str(raw_h).strip(),
                            "period": norm_p,
                            "period_kind": p_kind,
                            "fy": p_fy,
                            "quarter": p_q,
                            "is_forecast": _is_forecast_header(raw_h),
                        }
                if len(found_cols) > len(best_period_cols):
                    best_period_cols = found_cols
                    best_hdr_row = r_h

            if not best_period_cols:
                continue

            # Detect rightmost note column
            note_col_idx: int | None = None
            max_p_col = max(best_period_cols.keys())
            for c_n in range(max_p_col + 1, ws_v.max_column + 1):
                hdr_v = str(ws_v.cell(best_hdr_row, c_n).value or "").strip().lower()
                if any(k in hdr_v for k in ("note", "source", "comment", "备注", "来源")):
                    note_col_idx = c_n
                    break
            if note_col_idx is None and ws_v.max_column > max_p_col:
                note_col_idx = ws_v.max_column

            # Historical columns only (never audit forecast E/F columns as historical actuals)
            hist_cols = {
                c_idx: info
                for c_idx, info in best_period_cols.items()
                if not info["is_forecast"]
            }
            if not hist_cols:
                continue

            # Determine which historical columns to inspect
            if eff_mode == "update" and has_scoped_edits:
                scoped_coords = cm_touched_by_sheet.get(sh, set())
                scoped_col_letters = cm_rollover_cols.get(sh, set())
                for coord_s in scoped_coords:
                    parsed = _parse_coord(coord_s)
                    if parsed is not None:
                        scoped_col_letters.add(parsed[0])
                selected_hist_cols = {
                    c_idx: info
                    for c_idx, info in hist_cols.items()
                    if info["col"] in scoped_col_letters
                }
            else:
                # Build mode: recent 3 fiscal years + recent 8 quarters
                annuals = sorted(
                    [i for i in hist_cols.values() if i["period_kind"] == "annual"],
                    key=lambda x: (x["fy"] or 0, x["col_idx"]),
                )[-3:]
                quarters = sorted(
                    [i for i in hist_cols.values() if i["period_kind"] == "quarter"],
                    key=lambda x: (x["fy"] or 0, x["quarter"] or 0, x["col_idx"]),
                )[-8:]
                selected_hist_cols = {i["col_idx"]: i for i in (*annuals, *quarters)}

            if not selected_hist_cols:
                continue

            scoped_coords_sh = cm_touched_by_sheet.get(sh, set())

            for r in range(best_hdr_row + 1, ws_v.max_row + 1):
                # Row label across cols A..D
                label_parts = []
                for c_lbl in range(1, min(5, min(best_period_cols.keys()))):
                    lv = ws_v.cell(r, c_lbl).value
                    if isinstance(lv, str) and lv.strip():
                        label_parts.append(lv.strip())
                label = " ".join(label_parts).strip()
                if not label:
                    continue
                mkey = _normalize_metric_key(label)
                # In build mode, focus on core financial metrics
                if eff_mode == "build" and mkey not in {k for k, _ in _METRIC_ALIASES}:
                    continue

                note_text = ""
                if note_col_idx is not None:
                    nv = ws_v.cell(r, note_col_idx).value
                    if nv is not None:
                        note_text = str(nv).strip()

                for c_idx, pinfo in sorted(selected_hist_cols.items()):
                    coord = f"{pinfo['col']}{r}"
                    if eff_mode == "update" and scoped_coords_sh and pinfo["col"] not in cm_rollover_cols.get(sh, set()):
                        if coord not in scoped_coords_sh:
                            continue
                    cell_v = ws_v.cell(r, c_idx)
                    cell_f = ws_f.cell(r, c_idx)
                    val = cell_v.value
                    raw_f = cell_f.value
                    if isinstance(val, bool) or not isinstance(val, (int, float)):
                        # If workbook has no cached value on a plain literal, try raw_f
                        if not isinstance(raw_f, bool) and isinstance(raw_f, (int, float)):
                            val = raw_f
                        else:
                            continue
                    num_fmt = str(cell_f.number_format or "")
                    if _is_ratio_metric(mkey, label, num_fmt):
                        continue
                    formula_str = str(raw_f) if isinstance(raw_f, str) and raw_f.startswith("=") else None
                    per_share = _is_per_share_metric(mkey, label)
                    cell_scale = 1.0 if per_share else sheet_unit_scale
                    is_derived = bool(
                        pinfo["period_kind"] == "quarter"
                        and pinfo["quarter"] in (2, 3, 4)
                        and (_DERIVED_NOTE_RE.search(note_text) or _DERIVED_NOTE_RE.search(label))
                    )
                    extracted.append(
                        {
                            "sheet": sh,
                            "cell": coord,
                            "row": r,
                            "col": pinfo["col"],
                            "label": label,
                            "metric_key": mkey,
                            "period": pinfo["period"],
                            "period_raw": pinfo["raw"],
                            "period_kind": pinfo["period_kind"],
                            "fy": pinfo["fy"],
                            "quarter": pinfo["quarter"],
                            "value": float(val),
                            "formula": formula_str,
                            "unit_scale": cell_scale,
                            "unit_text": unit_text,
                            "per_share": per_share,
                            "note": note_text,
                            "derived_hint": is_derived,
                        }
                    )

        return extracted, workbook_meta
    finally:
        wb_val.close()
        wb_f.close()


def _index_structured_facts(
    raw_facts: Sequence[Mapping[str, Any]],
    *,
    default_source: str,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Index structured disclosure facts by ``(metric_key, normalized_period)``."""
    index: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for entry in raw_facts:
        if not isinstance(entry, Mapping):
            continue
        raw_val = entry.get("value")
        if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
            continue
        raw_metric = entry.get("metric_key") or entry.get("metric") or entry.get("label") or entry.get("concept") or ""
        mkey = _normalize_metric_key(str(raw_metric))
        raw_period = entry.get("period") or entry.get("fiscal_period") or ""
        norm_p, p_kind, p_fy, p_q = _normalize_period(raw_period)
        if not norm_p or p_kind == "other":
            continue
        unit_scale = _parse_unit_scale(
            str(entry.get("unit_text") or entry.get("unit") or ""),
            entry.get("unit_scale"),
        )
        per_share = _is_per_share_metric(mkey, str(raw_metric))
        if per_share and entry.get("unit_scale") is None:
            unit_scale = 1.0
        rec = {
            "metric_key": mkey,
            "period": norm_p,
            "period_kind": p_kind,
            "fy": p_fy,
            "quarter": p_q,
            "value": float(raw_val),
            "unit_scale": unit_scale,
            "source": str(entry.get("source") or default_source),
            "citation": str(entry.get("citation") or entry.get("filing") or entry.get("source") or default_source),
        }
        index.setdefault((mkey, norm_p), []).append(rec)
    return index


def _extract_facts_from_sec_companyfacts(
    sec_payload: Mapping[str, Any],
    *,
    ticker: str,
) -> list[dict[str, Any]]:
    """Extract normalized facts from either SEC EDGAR companyfacts JSON or pre-normalized facts list."""
    if not isinstance(sec_payload, Mapping):
        return []
    if isinstance(sec_payload.get("facts_list"), list):
        return [f for f in sec_payload["facts_list"] if isinstance(f, Mapping)]
    if isinstance(sec_payload.get("items"), list):
        return [f for f in sec_payload["items"] if isinstance(f, Mapping)]

    facts_root = sec_payload.get("facts")
    if not isinstance(facts_root, Mapping):
        return []

    out: list[dict[str, Any]] = []
    for taxonomy in ("us-gaap", "ifrs-full"):
        tax_map = facts_root.get(taxonomy)
        if not isinstance(tax_map, Mapping):
            continue
        for mkey, tags in _XBRL_TAG_MAP.items():
            for tag in tags:
                concept = tax_map.get(tag)
                if not isinstance(concept, Mapping):
                    continue
                units = concept.get("units")
                if not isinstance(units, Mapping):
                    continue
                for unit_name, rows in units.items():
                    if not isinstance(rows, list):
                        continue
                    for row in rows:
                        if not isinstance(row, Mapping):
                            continue
                        val = row.get("val")
                        if isinstance(val, bool) or not isinstance(val, (int, float)):
                            continue
                        fy = row.get("fy")
                        fp = str(row.get("fp") or "").upper()
                        form = str(row.get("form") or "SEC").upper()
                        if not fy or not fp:
                            continue
                        if fp == "FY":
                            period = f"FY{fy}"
                        elif fp in ("Q1", "Q2", "Q3", "Q4"):
                            period = f"{fp[1]}Q{int(fy) % 100:02d}"
                        else:
                            continue
                        # Distinguish 6M / 9M cumulative vs single-quarter via start/end dates when present
                        start_s = str(row.get("start") or "")
                        end_s = str(row.get("end") or "")
                        if fp in ("Q2", "Q3") and start_s and end_s:
                            try:
                                d0 = datetime.fromisoformat(start_s[:10])
                                d1 = datetime.fromisoformat(end_s[:10])
                                span_days = (d1 - d0).days
                                if 150 <= span_days <= 210:
                                    period = f"6M{fy}"
                                elif 240 <= span_days <= 300:
                                    period = f"9M{fy}"
                            except ValueError:
                                pass
                        out.append(
                            {
                                "metric_key": mkey,
                                "period": period,
                                "value": float(val),
                                "unit_scale": 1.0,
                                "unit_text": unit_name,
                                "source": "dalton_sec",
                                "citation": f"SEC EDGAR {form} ({ticker.upper()} {tag}, {row.get('end') or period})",
                            }
                        )
    return out


async def _fetch_default_sec_facts(ticker: str) -> tuple[list[dict[str, Any]], str | None]:
    """Fetch public SEC EDGAR XBRL company facts when ``dalton_sec`` capability is enabled."""
    if not is_mcp_server_enabled_by_capability("dalton_sec"):
        return [], "dalton_sec capability disabled"
    try:
        from plugins.dalton_sec import dalton_sec_mcp_server as sec_srv  # type: ignore[import-not-found]
    except Exception as exc:
        return [], f"dalton_sec unavailable: {exc}"
    try:
        status, cik, _err = await asyncio.to_thread(sec_srv._classify_sec_ticker, ticker)
        if status != "sec" or not cik:
            return [], f"non-SEC issuer or CIK not found for {ticker}"
        url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{str(cik).zfill(10)}.json"
        payload = await asyncio.to_thread(
            sec_srv._http_get_json, url, f"companyfacts_{cik}", 86400
        )
        return _extract_facts_from_sec_companyfacts(payload, ticker=ticker), None
    except Exception as exc:
        return [], f"SEC EDGAR fetch unavailable: {exc}"


async def _load_workspace_filings(
    backend: Any,
    *,
    filing_paths: Sequence[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Load structured facts and raw text snippets from workspace filing files."""
    facts: list[dict[str, Any]] = []
    snippets: list[dict[str, str]] = []
    for raw_p in filing_paths or ():
        rel = _norm_rel(str(raw_p))
        if not rel:
            continue
        low = rel.lower()
        if low.endswith(".json"):
            txt = await _backend_read_text(backend, rel)
            if not txt:
                continue
            try:
                doc = json.loads(txt)
            except Exception:
                continue
            if isinstance(doc, Mapping):
                if "facts" in doc and isinstance(doc.get("facts"), Mapping):
                    facts.extend(_extract_facts_from_sec_companyfacts(doc, ticker=str(doc.get("ticker") or "")))
                for list_key in ("facts", "items", "disclosures", "line_items"):
                    arr = doc.get(list_key)
                    if isinstance(arr, list):
                        for item in arr:
                            if isinstance(item, Mapping):
                                entry = dict(item)
                                entry.setdefault("source", "workspace_filing")
                                entry.setdefault("citation", rel)
                                facts.append(entry)
            elif isinstance(doc, list):
                for item in doc:
                    if isinstance(item, Mapping):
                        entry = dict(item)
                        entry.setdefault("source", "workspace_filing")
                        entry.setdefault("citation", rel)
                        facts.append(entry)
        elif low.endswith((".md", ".txt", ".html", ".htm")):
            txt = await _backend_read_text(backend, rel)
            if txt and txt.strip():
                snippets.append({"source": rel, "text": txt[:20000]})
        elif low.endswith(".pdf"):
            raw_pdf = await _backend_read_bytes(backend, rel)
            if raw_pdf:
                try:
                    import pypdf  # type: ignore[import-not-found]

                    reader = pypdf.PdfReader(io.BytesIO(raw_pdf))
                    pages = [p.extract_text() or "" for p in reader.pages[:15]]
                    joined = "\n".join(pages).strip()
                    if joined:
                        snippets.append({"source": rel, "text": joined[:20000]})
                except Exception:
                    logger.debug("PDF text extraction skipped for %s", rel)
    return facts, snippets


def _extract_facts_from_provenance(
    provenance_records: Mapping[str, Mapping[str, Any]] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    facts: list[dict[str, Any]] = []
    snippets: list[dict[str, str]] = []
    for pid, rec in (provenance_records or {}).items():
        if not isinstance(rec, Mapping):
            continue
        body = rec.get("body_inline") or rec.get("result_snippet") or ""
        src_lbl = str(rec.get("title") or rec.get("identifier") or rec.get("source_type") or pid)
        if isinstance(body, str) and body.strip():
            # Try parsing structured JSON body first
            stripped = body.strip()
            if stripped.startswith("{") or stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                    if isinstance(parsed, Mapping):
                        for lk in ("facts", "items", "disclosures"):
                            arr = parsed.get(lk)
                            if isinstance(arr, list):
                                for item in arr:
                                    if isinstance(item, Mapping):
                                        entry = dict(item)
                                        entry.setdefault("source", "provenance")
                                        entry.setdefault("citation", f"provenance:{pid} ({src_lbl})")
                                        facts.append(entry)
                except Exception:
                    pass
            snippets.append({"source": f"provenance:{pid} ({src_lbl})", "text": stripped[:12000]})
    return facts, snippets


def _verify_one_cell(
    cell: dict[str, Any],
    fact_index: dict[tuple[str, str], list[dict[str, Any]]],
    *,
    sources_unavailable: list[str],
) -> dict[str, Any]:
    """Deterministically verify one extracted model cell against indexed disclosure facts."""
    mkey = cell["metric_key"]
    period = cell["period"]
    fy = cell["fy"]
    quarter = cell["quarter"]
    model_val = float(cell["value"])
    model_scale = float(cell["unit_scale"])
    per_share = bool(cell["per_share"])

    def _make_item(
        verdict: str,
        *,
        expected_value: float | None = None,
        disclosed_value: float | None = None,
        disclosed_unit_scale: float | None = None,
        failure_type: str | None = None,
        check_type: str = "direct",
        source: str = "",
        reason: str = "",
    ) -> dict[str, Any]:
        return {
            "sheet": cell["sheet"],
            "cell": cell["cell"],
            "label": cell["label"],
            "metric_key": mkey,
            "period": period,
            "period_raw": cell["period_raw"],
            "model_value": model_val,
            "model_unit_scale": model_scale,
            "expected_value": expected_value,
            "disclosed_value": disclosed_value,
            "disclosed_unit_scale": disclosed_unit_scale,
            "verdict": verdict,
            "failure_type": failure_type,
            "check_type": check_type,
            "source": source,
            "reason": reason,
        }

    # 1. Cumulative-to-single-quarter derived check when cumulative pairs exist
    if cell["period_kind"] == "quarter" and fy is not None and quarter in (2, 3, 4):
        pair_periods: tuple[str, str] | None = None
        if quarter == 2:
            pair_periods = (f"6M{fy}", f"1Q{fy % 100:02d}")
        elif quarter == 3:
            pair_periods = (f"9M{fy}", f"6M{fy}")
        elif quarter == 4:
            pair_periods = (f"FY{fy}", f"9M{fy}")

        direct_hits = fact_index.get((mkey, period)) or []
        if pair_periods is not None and (cell.get("derived_hint") or not direct_hits):
            end_hits = fact_index.get((mkey, pair_periods[0])) or []
            prev_hits = fact_index.get((mkey, pair_periods[1])) or []
            if end_hits and prev_hits:
                end_f = end_hits[0]
                prev_f = prev_hits[0]
                end_in_model = end_f["value"] * (end_f["unit_scale"] / model_scale)
                prev_in_model = prev_f["value"] * (prev_f["unit_scale"] / model_scale)
                expected_q = end_in_model - prev_in_model
                tol = _unit_tolerance(model_scale, expected_q, per_share=per_share)
                cite = f"{end_f['citation']} ({pair_periods[0]}={end_in_model:,.2f}) - {prev_f['citation']} ({pair_periods[1]}={prev_in_model:,.2f})"
                if abs(model_val - expected_q) <= tol:
                    return _make_item(
                        "PASS",
                        expected_value=round(expected_q, 6),
                        disclosed_value=round(expected_q, 6),
                        disclosed_unit_scale=model_scale,
                        check_type="derived_quarter_diff",
                        source=cite,
                        reason=f"累计拆单季核验通过：{pair_periods[0]} - {pair_periods[1]} = {expected_q:,.2f}，模型值为 {model_val:,.2f}",
                    )
                unit_ratio = _is_power_of_ten_mismatch(model_val, expected_q)
                if unit_ratio is not None:
                    return _make_item(
                        "FAIL",
                        expected_value=round(expected_q, 6),
                        disclosed_value=round(expected_q, 6),
                        disclosed_unit_scale=model_scale,
                        failure_type="unit_mismatch",
                        check_type="derived_quarter_diff",
                        source=cite,
                        reason=(
                            f"单季差分数值存在量纲/单位抄错（相差 {unit_ratio:g}x）："
                            f"按 {pair_periods[0]} - {pair_periods[1]} 应为 {expected_q:,.2f}，模型写入 {model_val:,.2f}"
                        ),
                    )
                return _make_item(
                    "FAIL",
                    expected_value=round(expected_q, 6),
                    disclosed_value=round(expected_q, 6),
                    disclosed_unit_scale=model_scale,
                    failure_type="derived_quarter_diff_error",
                    check_type="derived_quarter_diff",
                    source=cite,
                    reason=(
                        f"累计拆单季差分计算错误：{pair_periods[0]} ({end_in_model:,.2f}) - "
                        f"{pair_periods[1]} ({prev_in_model:,.2f}) = {expected_q:,.2f}，模型写入 {model_val:,.2f}（差额 {model_val - expected_q:+,.2f}）"
                    ),
                )

    # 2. Direct single-period fact comparison
    direct_hits = fact_index.get((mkey, period)) or []
    if direct_hits:
        best_pass: dict[str, Any] | None = None
        best_fail: dict[str, Any] | None = None
        for hit in direct_hits:
            scale_ratio = hit["unit_scale"] / model_scale
            expected = hit["value"] * scale_ratio
            tol = _unit_tolerance(model_scale, expected, per_share=per_share)
            if abs(model_val - expected) <= tol:
                best_pass = _make_item(
                    "PASS",
                    expected_value=round(expected, 6),
                    disclosed_value=hit["value"],
                    disclosed_unit_scale=hit["unit_scale"],
                    check_type="direct",
                    source=hit["citation"],
                    reason=f"与一手披露一致：披露折算值 {expected:,.2f}，模型值 {model_val:,.2f}（来源：{hit['citation']}）",
                )
                break
            unit_ratio = _is_power_of_ten_mismatch(model_val, expected)
            if unit_ratio is not None:
                cand_fail = _make_item(
                    "FAIL",
                    expected_value=round(expected, 6),
                    disclosed_value=hit["value"],
                    disclosed_unit_scale=hit["unit_scale"],
                    failure_type="unit_mismatch",
                    check_type="direct",
                    source=hit["citation"],
                    reason=(
                        f"历史实数单位/量纲抄错（模型值约为披露折算值的 {unit_ratio:g} 倍）："
                        f"模型写入 {model_val:,.2f}（表头量纲 {model_scale:g}），一手披露折算应为 {expected:,.2f}（来源：{hit['citation']}）"
                    ),
                )
            else:
                cand_fail = _make_item(
                    "FAIL",
                    expected_value=round(expected, 6),
                    disclosed_value=hit["value"],
                    disclosed_unit_scale=hit["unit_scale"],
                    failure_type="value_mismatch",
                    check_type="direct",
                    source=hit["citation"],
                    reason=(
                        f"历史实数与一手披露不符：模型写入 {model_val:,.2f}，"
                        f"一手披露折算应为 {expected:,.2f}（差额 {model_val - expected:+,.2f}，来源：{hit['citation']}）"
                    ),
                )
            if best_fail is None:
                best_fail = cand_fail
        if best_pass is not None:
            return best_pass
        assert best_fail is not None
        return best_fail

    # 3. No matching disclosure evidence -> MISSING_EVIDENCE (never FAIL)
    unavail_note = f"（不可用来源：{'; '.join(sources_unavailable)}）" if sources_unavailable else ""
    return _make_item(
        "MISSING_EVIDENCE",
        check_type="derived_quarter_diff" if cell.get("derived_hint") else "direct",
        source="none",
        reason=f"可用一手披露来源未覆盖 {period} 的「{cell['label']}」，记为缺证据而非不通过{unavail_note}",
    )


def _render_audit_md(report: dict[str, Any]) -> str:
    counts = report["counts"]
    lines = [
        f"# 财务模型历史数字核验报告（{report['ticker']}）",
        "",
        f"- **模型文件**：`{report['model_path']}`",
        f"- **model_sha256**：`{report['model_sha256']}`",
        f"- **运行形态**：`{report['profile']}`",
        f"- **已启用披露来源**：{', '.join(report['sources_enabled']) or '无'}",
        f"- **实际命中来源**：{', '.join(report['sources_used']) or '无'}",
        f"- **核验汇总**：PASS = `{counts['PASS']}` | FAIL = `{counts['FAIL']}` | MISSING_EVIDENCE = `{counts['MISSING_EVIDENCE']}`",
    ]
    if report.get("sources_unavailable"):
        lines.append(f"- **不可用来源说明**：{'; '.join(report['sources_unavailable'])}")
    lines.extend(
        [
            "",
            "| 工作表与单元格 | 期间 | 行项 | 模型值 | 一手披露折算值 | 核验结论 | 类型 | 说明与来源 |",
            "|---|---|---|---:|---:|---|---|---|",
        ]
    )
    items = report.get("items") or []
    if not items:
        lines.append("| - | - | 无待核验历史实数格 | - | - | MISSING_EVIDENCE | - | 本轮未检测到需核验的历史实数格 |")
    else:
        for it in items:
            exp_s = f"{it['expected_value']:,.2f}" if it.get("expected_value") is not None else "N/A"
            mod_s = f"{it['model_value']:,.2f}"
            verdict = it["verdict"]
            ctype = it.get("failure_type") or it.get("check_type") or "-"
            reason = str(it.get("reason") or "").replace("|", "\\|").replace("\n", " ")
            lines.append(
                f"| `{it['sheet']}!{it['cell']}` | {it['period']} | {it['label']} | {mod_s} | {exp_s} | {verdict} | {ctype} | {reason} |"
            )
    lines.append("")
    return "\n".join(lines)


async def run_check_model_numbers(
    *,
    model_path: str,
    ticker: str,
    research_dir: str,
    backend: Any,
    coord_map_path: str | None = None,
    filing_paths: Sequence[str] | None = None,
    mode: str = "auto",
    workspace_id: str | None = None,
    user_id: str | None = None,
    thread_id: str | None = None,
    provenance_records: Mapping[str, Mapping[str, Any]] | None = None,
    sec_facts: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    sec_fetcher: Callable[[str], Awaitable[tuple[list[dict[str, Any]], str | None]]] | None = None,
    research_host_facts: Sequence[Mapping[str, Any]] | None = None,
    research_host_fetcher: Callable[[str], Awaitable[tuple[list[dict[str, Any]], str | None]]] | None = None,
    assist_fn: Any = None,
) -> dict[str, Any]:
    """Verify historical actuals and derived-quarter cells in ``model_path`` against primary disclosures."""
    _ = (user_id, thread_id)
    tk = str(ticker or "").strip().upper()
    norm_model_path = _norm_rel(model_path)
    norm_rdir = _norm_rel(research_dir).rstrip("/")
    dump_dir = f"{norm_rdir}/model_dump" if norm_rdir else "model_dump"
    audit_json_path = f"{dump_dir}/model-audit.json"
    audit_md_path = f"{dump_dir}/model-audit.md"

    xlsx_bytes = await _backend_read_bytes(backend, norm_model_path)
    if not xlsx_bytes:
        return {
            "ok": False,
            "error": f"模型文件不存在或无法读取：{norm_model_path}",
            "model_path": norm_model_path,
            "model_sha256": None,
            "audit_json_path": audit_json_path,
            "audit_md_path": audit_md_path,
            "counts": {"PASS": 0, "FAIL": 0, "MISSING_EVIDENCE": 0},
            "fail_items": [],
            "missing_evidence_items": [],
        }

    model_sha256 = hashlib.sha256(xlsx_bytes).hexdigest()

    # Read coord_map.json if present
    eff_cm_path = _norm_rel(coord_map_path) if coord_map_path else f"{dump_dir}/coord_map.json"
    cm_doc: dict[str, Any] | None = None
    cm_txt = await _backend_read_text(backend, eff_cm_path)
    if cm_txt:
        try:
            parsed_cm = json.loads(cm_txt)
            if isinstance(parsed_cm, dict):
                cm_doc = parsed_cm
        except Exception:
            cm_doc = None

    cells, wb_meta = _extract_model_historical_cells(
        xlsx_bytes,
        ticker=tk,
        coord_map=cm_doc,
        mode=mode,
    )

    profile_name = resolve_profile().value
    sources_enabled: list[str] = ["workspace_filings", "provenance"]
    sources_used: list[str] = []
    sources_unavailable: list[str] = []
    all_facts: list[dict[str, Any]] = []
    text_snippets: list[dict[str, str]] = []

    # Source 1: Workspace filing files
    ws_facts, ws_snippets = await _load_workspace_filings(backend, filing_paths=filing_paths)
    if ws_facts or ws_snippets:
        sources_used.append("workspace_filings")
        all_facts.extend(ws_facts)
        text_snippets.extend(ws_snippets)

    # Source 2: Server provenance_records
    eff_prov = provenance_records
    if eff_prov is None and workspace_id:
        try:
            from src.dalton.publish.service import _load_workspace_provenance

            eff_prov = await _load_workspace_provenance(workspace_id, initial_limit=60, max_limit=120)
        except Exception as exc:
            sources_unavailable.append(f"provenance不可用({type(exc).__name__})")
            eff_prov = {}
    prov_facts, prov_snippets = _extract_facts_from_provenance(eff_prov)
    if prov_facts or prov_snippets:
        sources_used.append("provenance")
        all_facts.extend(prov_facts)
        text_snippets.extend(prov_snippets)

    # Source 3: Public dalton_sec (enabled in both Core and Everflow)
    if is_mcp_server_enabled_by_capability("dalton_sec"):
        sources_enabled.append("dalton_sec")
        if sec_facts is not None:
            extracted_sec = (
                _extract_facts_from_sec_companyfacts(sec_facts, ticker=tk)
                if isinstance(sec_facts, Mapping)
                else [dict(x) for x in sec_facts if isinstance(x, Mapping)]
            )
            if extracted_sec:
                sources_used.append("dalton_sec")
                all_facts.extend(extracted_sec)
        elif sec_fetcher is not None:
            try:
                fetched_sec, sec_err = await sec_fetcher(tk)
                if fetched_sec:
                    sources_used.append("dalton_sec")
                    all_facts.extend(fetched_sec)
                elif sec_err:
                    sources_unavailable.append(sec_err)
            except Exception as exc:
                sources_unavailable.append(f"dalton_sec调用失败({exc})")
        else:
            fetched_sec, sec_err = await _fetch_default_sec_facts(tk)
            if fetched_sec:
                sources_used.append("dalton_sec")
                all_facts.extend(fetched_sec)
            elif sec_err:
                sources_unavailable.append(sec_err)

    # Source 4: Everflow-only research host connectors (strictly capability-gated)
    research_host_allowed = has_capability(CapabilityId.RESEARCHDATA_BRIDGE) or has_capability(
        CapabilityId.CN_HK
    )
    if research_host_allowed:
        sources_enabled.append("research_host")
        if research_host_facts is not None:
            rh_list = [dict(x) for x in research_host_facts if isinstance(x, Mapping)]
            if rh_list:
                sources_used.append("research_host")
                all_facts.extend(rh_list)
        elif research_host_fetcher is not None:
            try:
                fetched_rh, rh_err = await research_host_fetcher(tk)
                if fetched_rh:
                    sources_used.append("research_host")
                    all_facts.extend(fetched_rh)
                elif rh_err:
                    sources_unavailable.append(rh_err)
            except Exception as exc:
                sources_unavailable.append(f"研究宿主连接器不可用({exc})")

    # Optional assist_json citation extraction when unstructured text snippets exist
    # and structured facts do not yet cover all cells (Python still does all math!).
    fact_index = _index_structured_facts(all_facts, default_source="primary_disclosure")
    if text_snippets and assist_fn is not None:
        uncovered = [c for c in cells if not fact_index.get((c["metric_key"], c["period"]))]
        if uncovered:
            try:
                assist_facts = await assist_fn(
                    ticker=tk,
                    cells=uncovered,
                    snippets=text_snippets,
                )
                if isinstance(assist_facts, list) and assist_facts:
                    all_facts.extend(f for f in assist_facts if isinstance(f, Mapping))
                    fact_index = _index_structured_facts(all_facts, default_source="filing_citation")
            except Exception as exc:
                sources_unavailable.append(f"引文提取不可用({exc})")

    items: list[dict[str, Any]] = []
    counts = {"PASS": 0, "FAIL": 0, "MISSING_EVIDENCE": 0}
    fail_items: list[str] = []
    missing_items: list[str] = []

    for cell in cells:
        verdict_item = _verify_one_cell(
            cell,
            fact_index,
            sources_unavailable=sources_unavailable,
        )
        items.append(verdict_item)
        v = verdict_item["verdict"]
        counts[v] = counts.get(v, 0) + 1
        brief = f"`{verdict_item['sheet']}!{verdict_item['cell']}`（{verdict_item['period']} {verdict_item['label']}）：{verdict_item['reason']}"
        if v == "FAIL":
            fail_items.append(brief)
        elif v == "MISSING_EVIDENCE":
            missing_items.append(brief)

    report: dict[str, Any] = {
        "schema_version": 1,
        "ticker": tk,
        "model_path": norm_model_path,
        "model_sha256": model_sha256,
        "mode": wb_meta["mode"],
        "profile": profile_name,
        "sources_enabled": sources_enabled,
        "sources_used": list(dict.fromkeys(sources_used)),
        "sources_unavailable": list(dict.fromkeys(sources_unavailable)),
        "checked_count": len(items),
        "counts": counts,
        "items": items,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }

    audit_md = _render_audit_md(report)
    await _backend_write_text(
        backend,
        audit_json_path,
        json.dumps(report, indent=2, ensure_ascii=False) + "\n",
    )
    await _backend_write_text(backend, audit_md_path, audit_md)

    summary = (
        f"历史数字核验完成（{tk}，sha256={model_sha256[:12]}）："
        f"PASS={counts['PASS']}、FAIL={counts['FAIL']}、MISSING_EVIDENCE={counts['MISSING_EVIDENCE']}，"
        f"报告已写入 {audit_md_path} 与 {audit_json_path}。"
    )
    return {
        "ok": True,
        "model_path": norm_model_path,
        "model_sha256": model_sha256,
        "audit_json_path": audit_json_path,
        "audit_md_path": audit_md_path,
        "counts": counts,
        "pass_count": counts["PASS"],
        "fail_count": counts["FAIL"],
        "missing_evidence_count": counts["MISSING_EVIDENCE"],
        "fail_items": fail_items,
        "missing_evidence_items": missing_items,
        "sources_enabled": sources_enabled,
        "sources_used": report["sources_used"],
        "sources_unavailable": report["sources_unavailable"],
        "summary": summary,
    }


def create_model_audit_tools(filesystem_backend: Any = None) -> list[BaseTool]:
    """Build ``[check_model_numbers]`` bound to ``filesystem_backend``."""

    @tool("check_model_numbers")
    async def _check_model_numbers(
        model_path: str,
        ticker: str,
        research_dir: str,
        coord_map_path: str | None = None,
        filing_paths: list[str] | None = None,
        mode: str = "auto",
        *,
        config: RunnableConfig,
        tool_call_id: Annotated[str, InjectedToolCallId] = "",
    ) -> str:
        """核验财务模型中本轮新写或修改的历史实际值与累计拆单季衍生格，对照一手财报原文与公开披露数据检查单位与算术差分。

        核验结果绑定当前模型的 64 位 SHA-256 哈希，自动写入 `<research_dir>/model_dump/model-audit.json` 与 `model-audit.md`。
        披露来源按当前部署能力自动选用（默认使用美国证券交易委员会〔SEC〕公开披露与工作区财报材料；可用时额外核对已接入的机构披露源）。某个来源暂不可用或财报未披露该行项时，该项记为 `MISSING_EVIDENCE`（缺证据），不会误判为 `FAIL`（不通过）。
        Returns: JSON 字符串，包含 `ok`、`model_path`、`model_sha256`、`audit_json_path`、`audit_md_path`、`counts`（`PASS`/`FAIL`/`MISSING_EVIDENCE`）、`fail_items`、`missing_evidence_items` 与 `summary`。
        """
        _ = tool_call_id
        user_id, workspace_id, thread_id, _ = _extract_run_identity(config)
        res = await run_check_model_numbers(
            model_path=model_path,
            ticker=ticker,
            research_dir=research_dir,
            backend=filesystem_backend,
            coord_map_path=coord_map_path,
            filing_paths=filing_paths,
            mode=mode,
            workspace_id=workspace_id,
            user_id=user_id,
            thread_id=thread_id,
        )
        return json.dumps(res, ensure_ascii=False)

    return [_check_model_numbers]


_DEFAULT_MODEL_AUDIT_TOOLS = create_model_audit_tools(None)
check_model_numbers = _DEFAULT_MODEL_AUDIT_TOOLS[0]
