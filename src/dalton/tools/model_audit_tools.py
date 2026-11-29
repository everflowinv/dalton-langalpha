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
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timezone
from html.parser import HTMLParser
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
        "basic_eps",
        (
            "basic earnings per ads",
            "basic epads",
            "basic eps",
            "basic earnings per share",
            "基本每股收益",
            "基本每ads收益",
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
            "摊薄每股收益",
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
    "basic_eps": (
        "EarningsPerShareBasic",
        "BasicEarningsLossPerShare",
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


_MAX_BINARY_DOWNLOAD_BYTES = 50 * 1024 * 1024

_MONTH_NAME_MAP: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}
_FY_END_EN_RE = re.compile(
    r"(?:fy\s*ends?|fiscal\s*year\s*ends?(?:\s*in)?)\s*[:：]?\s*(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|\d{1,2})",
    re.IGNORECASE,
)
_FY_END_ZH_RE = re.compile(r"财年(?:截止|结束于?)\s*(\d{1,2})\s*月")
_INSTANT_METRICS: frozenset[str] = frozenset({"cash_and_equivalents"})


def _normalize_currency(raw: Any) -> str | None:
    """Normalize currency token from unit text, SEC unit key, or row label."""
    s = str(raw or "").strip()
    if not s:
        return None
    # For SEC units like "USD/shares", "CNY/shares", inspect numerator before "/"
    head = s.split("/", 1)[0].strip()
    low = head.lower()
    if re.search(r"(?:^|[^a-z])(rmb|cny|renminbi)(?:$|[^a-z])", low) or "人民币" in head:
        return "CNY"
    if re.search(r"(?:^|[^a-z])(hkd|hk\$)(?:$|[^a-z])", low) or "港元" in head or "港币" in head:
        return "HKD"
    if re.search(r"(?:^|[^a-z])(usd|us\$)(?:$|[^a-z])", low) or "美元" in head or "$" in head:
        if "hk$" not in low and "hkd" not in low:
            return "USD"
    if re.search(r"(?:^|[^a-z])(eur|euro)(?:$|[^a-z])", low) or "€" in head or "欧元" in head:
        return "EUR"
    if re.search(r"(?:^|[^a-z])(gbp)(?:$|[^a-z])", low) or "£" in head or "英镑" in head:
        return "GBP"
    if re.search(r"(?:^|[^a-z])(jpy|yen)(?:$|[^a-z])", low) or "日元" in head:
        return "JPY"
    if "亿元" in head or "百万元" in head or "千元" in head:
        return "CNY"
    return None


def _normalize_accounting_basis(
    raw: Any = None,
    *,
    taxonomy: str | None = None,
    default: str = "unknown",
) -> str:
    """Normalize disclosure accounting basis to ``non_gaap`` | ``gaap`` | ``ifrs`` | ``statutory`` | ``unknown``."""
    txt = str(raw or "").strip().lower()
    if any(
        tok in txt
        for tok in (
            "non-gaap",
            "non gaap",
            "nongaap",
            "non-ifrs",
            "non ifrs",
            "nonifrs",
            "adjusted",
            "adj.",
            "非公认",
            "经调整",
            "非国际财务报告",
        )
    ):
        return "non_gaap"
    tax = str(taxonomy or "").strip().lower()
    if tax == "ifrs-full" or "ifrs" in txt or "国际财务报告准则" in txt:
        return "ifrs"
    if tax == "us-gaap" or "us-gaap" in txt or "us gaap" in txt or "gaap" in txt or "公认会计准则" in txt:
        return "gaap"
    if txt in ("statutory", "reported", "as_reported", "法定"):
        return "statutory"
    return default


def _detect_eps_type(metric_key: str, label: str = "") -> str | None:
    """Return ``basic`` | ``diluted`` | ``None`` for EPS metrics."""
    low = f"{metric_key} {label}".lower()
    if not _is_per_share_metric(metric_key, label):
        return None
    has_basic = ("basic" in low or "基本" in low) and "basic_eps" in metric_key or (
        ("basic" in low or "基本" in low) and not ("diluted" in low or "稀释" in low or "摊薄" in low)
    )
    has_diluted = "diluted" in low or "稀释" in low or "摊薄" in low
    if has_basic and not has_diluted:
        return "basic"
    if has_diluted and not has_basic:
        return "diluted"
    if metric_key == "basic_eps":
        return "basic"
    if metric_key == "diluted_eps" and ("diluted" in low or "稀释" in low or "摊薄" in low):
        return "diluted"
    return None


def _detect_share_basis(label: str = "", unit_text: str = "", explicit: Any = None) -> str | None:
    """Return ``ads`` | ``ordinary`` | ``None`` for per-share metrics."""
    low = f"{explicit or ''} {label} {unit_text}".lower()
    if any(tok in low for tok in ("ads", "epads", "每ads", "每 ads")):
        return "ads"
    if any(tok in low for tok in ("ordinary", "per share", "/shares", "per_share", "每普通股", "每股")):
        return "ordinary"
    return None


def _detect_fy_end_month_from_text(text: str) -> int | None:
    if not text:
        return None
    m_en = _FY_END_EN_RE.search(text)
    if m_en:
        tok = m_en.group(1).strip().lower()
        if tok.isdigit():
            val = int(tok)
            if 1 <= val <= 12:
                return val
        elif tok in _MONTH_NAME_MAP:
            return _MONTH_NAME_MAP[tok]
    m_zh = _FY_END_ZH_RE.search(text)
    if m_zh:
        val = int(m_zh.group(1))
        if 1 <= val <= 12:
            return val
    return None


def _snap_period_end_ym(dt: datetime) -> tuple[int, int]:
    """Snap early-month 52/53-week retail calendar end dates (day 1..7) to the prior month."""
    if dt.day <= 7:
        if dt.month == 1:
            return dt.year - 1, 12
        return dt.year, dt.month - 1
    return dt.year, dt.month


def _fiscal_period_from_dates(
    *,
    start_s: str | None,
    end_s: str | None,
    fy_end_month: int,
    is_instant: bool,
) -> tuple[str, str, int, int | None] | None:
    """Deterministically derive ``(period_code, kind, fact_fy, q_or_months)`` from ``start``/``end`` and ``fy_end_month``."""
    if not end_s or len(end_s) < 10:
        return None
    try:
        d1 = datetime.fromisoformat(end_s[:10])
    except ValueError:
        return None

    eff_y, eff_m = _snap_period_end_ym(d1)
    months_into_fy = ((eff_m - fy_end_month - 1) % 12) + 1
    fact_fy = eff_y if eff_m <= fy_end_month else eff_y + 1

    if is_instant:
        if months_into_fy == 12:
            return f"FY{fact_fy}", "annual", fact_fy, None
        if months_into_fy in (3, 6, 9):
            q = months_into_fy // 3
            return f"{q}Q{fact_fy % 100:02d}", "quarter", fact_fy, q
        return None

    # Duration/flow facts MUST have an explicit start date; never trust filing-level fy/fp alone.
    if not start_s or len(start_s) < 10:
        return None
    try:
        d0 = datetime.fromisoformat(start_s[:10])
    except ValueError:
        return None
    span_days = (d1 - d0).days
    if span_days <= 0:
        return None

    # Single quarter (~90 days)
    if 75 <= span_days <= 105:
        if months_into_fy in (3, 6, 9, 12):
            q = months_into_fy // 3
            return f"{q}Q{fact_fy % 100:02d}", "quarter", fact_fy, q
        return None
    # 6M cumulative (~180 days)
    if 165 <= span_days <= 198:
        if months_into_fy == 6:
            return f"6M{fact_fy}", "cumulative", fact_fy, 6
        return None
    # 9M cumulative (~270 days)
    if 255 <= span_days <= 290:
        if months_into_fy == 9:
            return f"9M{fact_fy}", "cumulative", fact_fy, 9
        return None
    # Full fiscal year (~365 days)
    if 345 <= span_days <= 385:
        if months_into_fy == 12:
            return f"FY{fact_fy}", "annual", fact_fy, None
        return None
    return None


def _has_remote_binary_download(backend: Any) -> bool:
    if backend is None:
        return False
    if callable(getattr(backend, "adownload_files", None)):
        return True
    if callable(getattr(backend, "adownload_file_bytes_capped", None)):
        return True
    inner = getattr(backend, "sandbox", None)
    return inner is not None and callable(getattr(inner, "adownload_file_bytes", None))


async def _backend_read_bytes(backend: Any, rel_path: str) -> bytes | None:
    if backend is None:
        return None
    norm = _norm_rel(rel_path)
    has_remote = _has_remote_binary_download(backend)

    # 1. Standard SandboxBackend / CompositeFilesystemBackend batch download interface
    adownload_files = getattr(backend, "adownload_files", None)
    if callable(adownload_files):
        try:
            responses = await adownload_files([norm])
            if isinstance(responses, Sequence):
                for resp in responses:
                    err = getattr(resp, "error", None)
                    content = getattr(resp, "content", None)
                    if not err and isinstance(content, (bytes, bytearray)) and len(content) > 0:
                        return bytes(content)
        except Exception as exc:
            logger.debug("adownload_files failed for %s: %s", norm, exc)

    # 2. Capped binary download interface (SandboxBackend / CompositeFilesystemBackend)
    adownload_capped = getattr(backend, "adownload_file_bytes_capped", None)
    if callable(adownload_capped):
        try:
            raw = await adownload_capped(norm, lambda _head: _MAX_BINARY_DOWNLOAD_BYTES)
            if isinstance(raw, (bytes, bytearray)) and len(raw) > 0:
                return bytes(raw)
        except Exception as exc:
            logger.debug("adownload_file_bytes_capped failed for %s: %s", norm, exc)

    # 3. Direct PTCSandbox underlying binary download if exposed on backend.sandbox
    inner_sandbox = getattr(backend, "sandbox", None)
    inner_dl = getattr(inner_sandbox, "adownload_file_bytes", None) if inner_sandbox is not None else None
    if callable(inner_dl):
        try:
            norm_path = (
                backend.normalize_path(norm)
                if callable(getattr(backend, "normalize_path", None))
                else norm
            )
            raw = await inner_dl(norm_path)
            if isinstance(raw, (bytes, bytearray)) and len(raw) > 0:
                return bytes(raw)
        except Exception as exc:
            logger.debug("sandbox.adownload_file_bytes failed for %s: %s", norm, exc)

    # 4. Only read local filesystem when backend has NO remote download interface at all
    if not has_remote:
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
    aread_text = getattr(backend, "aread_text", None)
    if callable(aread_text):
        try:
            txt = await aread_text(norm)
            if isinstance(txt, str):
                return txt
        except Exception as exc:
            logger.debug("aread_text failed for %s: %s", norm, exc)
    raw = await _backend_read_bytes(backend, norm)
    if raw is not None:
        try:
            return raw.decode("utf-8", errors="replace")
        except Exception:
            return None
    return None


def _validate_write_text_result(rel_path: str, result: Any) -> None:
    """Validate return value of ``awrite_text`` (bool or WriteTextResult TypedDict)."""
    if result is True:
        return
    if isinstance(result, Mapping):
        if bool(result.get("success", False)) and not result.get("error"):
            return
        detail = result.get("error") or result.get("message") or str(result)
        raise RuntimeError(f"写入 {rel_path} 失败：{detail}")
    if hasattr(result, "error") and getattr(result, "error"):
        raise RuntimeError(f"写入 {rel_path} 失败：{getattr(result, 'error')}")
    if hasattr(result, "success"):
        if bool(getattr(result, "success")):
            return
        raise RuntimeError(f"写入 {rel_path} 失败：success=False")
    raise RuntimeError(f"写入 {rel_path} 返回未确认结果：{result!r}")


async def _backend_write_text(backend: Any, rel_path: str, text: str) -> None:
    if backend is None:
        raise RuntimeError("filesystem backend is unavailable")
    norm = _norm_rel(rel_path)
    awrite_text = getattr(backend, "awrite_text", None)
    if callable(awrite_text):
        res = await awrite_text(norm, text)
        _validate_write_text_result(norm, res)
        return
    aupload_files = getattr(backend, "aupload_files", None)
    if callable(aupload_files):
        responses = await aupload_files([(norm, text.encode("utf-8"))])
        if not isinstance(responses, Sequence) or len(responses) == 0:
            raise RuntimeError(f"aupload_files 未返回 {norm} 的写入结果")
        err = getattr(responses[0], "error", None)
        if err:
            raise RuntimeError(f"aupload_files 写入 {norm} 失败：{err}")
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
        detected_fy_end_month: int | None = None
        workbook_meta: dict[str, Any] = {
            "target_sheets": target_sheets,
            "mode": eff_mode,
            "fiscal_year_end_month": None,
        }

        for sh in target_sheets:
            if sh not in wb_val.sheetnames:
                continue
            ws_v = wb_val[sh]
            ws_f = wb_f[sh]

            # Detect unit text, currency, accounting basis hint, and fiscal year end month in rows 1..4 cols 1..6
            unit_text = ""
            sheet_fy_end_month: int | None = None
            sheet_basis_hint = "statutory"
            for r_u in range(1, min(5, ws_v.max_row + 1)):
                for c_u in range(1, min(7, ws_v.max_column + 1)):
                    v_u = ws_v.cell(r_u, c_u).value
                    if not isinstance(v_u, str) or not v_u.strip():
                        continue
                    s_u = v_u.strip()
                    low_u = s_u.lower()
                    if not unit_text and any(
                        tok in low_u
                        for tok in ("mm", "mn", "million", "billion", "thousand", "百万", "千元", "十亿", "亿元", "rmb", "cny", "usd", "hkd", "$", "eur", "gbp")
                    ):
                        unit_text = s_u
                    if sheet_fy_end_month is None:
                        fy_m = _detect_fy_end_month_from_text(s_u)
                        if fy_m is not None:
                            sheet_fy_end_month = fy_m
                    if sheet_basis_hint == "statutory":
                        hb = _normalize_accounting_basis(s_u, default="unknown")
                        if hb in ("gaap", "ifrs"):
                            sheet_basis_hint = hb
            if sheet_fy_end_month is not None and detected_fy_end_month is None:
                detected_fy_end_month = sheet_fy_end_month
                workbook_meta["fiscal_year_end_month"] = detected_fy_end_month
            sheet_unit_scale = _parse_unit_scale(unit_text)
            sheet_currency = _normalize_currency(unit_text)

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
            current_section_basis = sheet_basis_hint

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

                # Track section headers (rows with label and no numeric values in period cols)
                has_any_num = any(
                    not isinstance(ws_v.cell(r, c_i).value, bool)
                    and isinstance(ws_v.cell(r, c_i).value, (int, float))
                    for c_i in best_period_cols
                )
                if not has_any_num:
                    sec_b = _normalize_accounting_basis(label, default="unknown")
                    if sec_b != "unknown":
                        current_section_basis = sec_b
                    elif any(
                        tok in label.lower()
                        for tok in ("income statement", "balance sheet", "cash flow", "利润表", "资产负债表", "现金流量表")
                    ):
                        current_section_basis = sheet_basis_hint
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

                row_currency = _normalize_currency(label) or sheet_currency
                row_basis = _normalize_accounting_basis(
                    f"{label} {note_text}",
                    default=current_section_basis,
                )
                per_share = _is_per_share_metric(mkey, label)
                eps_type = _detect_eps_type(mkey, label) if per_share else None
                share_basis = _detect_share_basis(label, f"{unit_text} {note_text}") if per_share else None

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
                            "currency": row_currency,
                            "accounting_basis": row_basis,
                            "per_share": per_share,
                            "eps_type": eps_type,
                            "share_basis": share_basis,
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
    """Index structured disclosure facts by ``(metric_key, normalized_period)`` with comparability metadata."""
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
        unit_text = str(entry.get("unit_text") or entry.get("unit") or "")
        unit_scale = _parse_unit_scale(unit_text, entry.get("unit_scale"))
        per_share = _is_per_share_metric(mkey, str(raw_metric))
        if per_share and entry.get("unit_scale") is None:
            unit_scale = 1.0
        currency = _normalize_currency(entry.get("currency")) or _normalize_currency(unit_text)
        taxonomy = str(entry.get("taxonomy") or "").strip().lower() or None
        raw_basis = entry.get("accounting_basis") or entry.get("basis") or entry.get("standard") or ""
        acc_basis = _normalize_accounting_basis(
            raw_basis or str(raw_metric),
            taxonomy=taxonomy,
            default="statutory" if str(entry.get("source") or default_source) == "dalton_sec" else "unknown",
        )
        # If explicit basis was omitted on non-SEC structured fact, check citation/label;
        # statutory primary disclosure defaults to "statutory" ONLY if explicitly statutory or no non-gaap conflict.
        if acc_basis == "unknown" and not raw_basis:
            cit_b = _normalize_accounting_basis(entry.get("citation") or "", default="unknown")
            if cit_b != "unknown":
                acc_basis = cit_b
            elif str(entry.get("source") or default_source) in ("dalton_sec", "workspace_filing", "provenance", "research_host", "filing_citation"):
                acc_basis = "statutory"
        eps_type = (
            str(entry.get("eps_type") or "").strip().lower() or _detect_eps_type(mkey, str(raw_metric))
            if per_share
            else None
        )
        share_basis = (
            _detect_share_basis(str(raw_metric), unit_text, entry.get("share_basis"))
            if per_share
            else None
        )
        filed_s = str(entry.get("filed") or entry.get("filing_date") or "").strip()[:10]
        form_s = str(entry.get("form") or "").strip().upper()
        is_amended = bool(entry.get("is_amended") or entry.get("restated") or form_s.endswith("/A"))
        rec = {
            "metric_key": mkey,
            "period": norm_p,
            "period_kind": p_kind,
            "fy": p_fy,
            "quarter": p_q,
            "value": float(raw_val),
            "unit_scale": unit_scale,
            "unit_text": unit_text,
            "currency": currency,
            "accounting_basis": acc_basis,
            "scope": str(entry.get("scope") or entry.get("basis_scope") or "").strip().lower() or None,
            "taxonomy": taxonomy,
            "concept": str(entry.get("concept") or "").strip() or None,
            "eps_type": eps_type,
            "share_basis": share_basis,
            "filed": filed_s,
            "form": form_s,
            "accn": str(entry.get("accn") or "").strip() or None,
            "is_amended": is_amended,
            "start": str(entry.get("start") or "").strip()[:10] or None,
            "end": str(entry.get("end") or "").strip()[:10] or None,
            "source": str(entry.get("source") or default_source),
            "citation": str(entry.get("citation") or entry.get("filing") or entry.get("source") or default_source),
        }
        index.setdefault((mkey, norm_p), []).append(rec)
    return index


def _infer_sec_fy_end_month(facts_root: Mapping[str, Any]) -> int | None:
    """Infer issuer fiscal-year-end month from SEC XBRL full-year duration facts (or Q1/6M/9M start dates)."""
    fy_end_counts: Counter[int] = Counter()
    start_month_counts: Counter[int] = Counter()
    for taxonomy in ("us-gaap", "ifrs-full"):
        tax_map = facts_root.get(taxonomy)
        if not isinstance(tax_map, Mapping):
            continue
        for mkey, tags in _XBRL_TAG_MAP.items():
            if mkey in _INSTANT_METRICS:
                continue
            for tag in tags:
                concept = tax_map.get(tag)
                if not isinstance(concept, Mapping):
                    continue
                units = concept.get("units")
                if not isinstance(units, Mapping):
                    continue
                for rows in units.values():
                    if not isinstance(rows, list):
                        continue
                    for row in rows:
                        if not isinstance(row, Mapping):
                            continue
                        start_s = str(row.get("start") or "").strip()[:10]
                        end_s = str(row.get("end") or "").strip()[:10]
                        if len(start_s) < 10 or len(end_s) < 10:
                            continue
                        try:
                            d0 = datetime.fromisoformat(start_s)
                            d1 = datetime.fromisoformat(end_s)
                        except ValueError:
                            continue
                        span = (d1 - d0).days
                        form = str(row.get("form") or "").upper()
                        if 345 <= span <= 385:
                            _, eff_m = _snap_period_end_ym(d1)
                            weight = 3 if form in ("10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A") else 1
                            fy_end_counts[eff_m] += weight
                        elif 165 <= span <= 290:
                            # 6M/9M cumulative always starts at fiscal year start month
                            fy_end_m = ((d0.month - 2) % 12) + 1
                            start_month_counts[fy_end_m] += 1
    if fy_end_counts:
        return fy_end_counts.most_common(1)[0][0]
    if start_month_counts:
        return start_month_counts.most_common(1)[0][0]
    return None


def _extract_facts_from_sec_companyfacts(
    sec_payload: Mapping[str, Any],
    *,
    ticker: str,
    fiscal_year_end_month: int | None = None,
) -> list[dict[str, Any]]:
    """Extract normalized facts from SEC EDGAR companyfacts JSON using ``start``/``end`` and issuer FY.

    Never assigns a fact's period from filing-level ``fy``/``fp`` alone (which would contaminate
    the current period with prior-year comparative rows in the same 10-K/10-Q/20-F).
    """
    if not isinstance(sec_payload, Mapping):
        return []
    if isinstance(sec_payload.get("facts_list"), list):
        return [dict(f) for f in sec_payload["facts_list"] if isinstance(f, Mapping)]
    if isinstance(sec_payload.get("items"), list):
        return [dict(f) for f in sec_payload["items"] if isinstance(f, Mapping)]

    facts_root = sec_payload.get("facts")
    if not isinstance(facts_root, Mapping):
        return []

    inferred_fy_end = _infer_sec_fy_end_month(facts_root)
    payload_fy_end = sec_payload.get("fiscal_year_end_month")
    if isinstance(payload_fy_end, int) and 1 <= payload_fy_end <= 12:
        eff_fy_end = payload_fy_end
    elif fiscal_year_end_month is not None and 1 <= fiscal_year_end_month <= 12:
        if inferred_fy_end is not None and inferred_fy_end != fiscal_year_end_month:
            # Model fiscal year end conflicts with issuer's actual SEC full-year filing end month:
            # cannot confirm period comparability -> emit no misleadingly mapped facts.
            return []
        eff_fy_end = fiscal_year_end_month
    elif inferred_fy_end is not None:
        eff_fy_end = inferred_fy_end
    else:
        eff_fy_end = 12

    out: list[dict[str, Any]] = []
    for taxonomy in ("us-gaap", "ifrs-full"):
        tax_map = facts_root.get(taxonomy)
        if not isinstance(tax_map, Mapping):
            continue
        acc_basis = "gaap" if taxonomy == "us-gaap" else "ifrs"
        for mkey, tags in _XBRL_TAG_MAP.items():
            is_instant = mkey in _INSTANT_METRICS
            per_share = mkey in ("basic_eps", "diluted_eps")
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
                    curr = _normalize_currency(unit_name)
                    if not curr:
                        continue
                    sb = _detect_share_basis(tag, unit_name) if per_share else None
                    if per_share and sb is None:
                        sb = "ordinary" if "/shares" in str(unit_name).lower() else None
                    eps_t = "basic" if mkey == "basic_eps" else ("diluted" if mkey == "diluted_eps" else None)
                    for row in rows:
                        if not isinstance(row, Mapping):
                            continue
                        val = row.get("val")
                        if isinstance(val, bool) or not isinstance(val, (int, float)):
                            continue
                        start_s = str(row.get("start") or "").strip()[:10]
                        end_s = str(row.get("end") or "").strip()[:10]
                        derived_p = _fiscal_period_from_dates(
                            start_s=start_s or None,
                            end_s=end_s or None,
                            fy_end_month=eff_fy_end,
                            is_instant=is_instant,
                        )
                        if derived_p is None:
                            continue
                        period, _pkind, fact_fy, _pq = derived_p
                        form = str(row.get("form") or "SEC").upper()
                        filed_s = str(row.get("filed") or "").strip()[:10]
                        accn_s = str(row.get("accn") or "").strip()
                        base_rec = {
                            "metric_key": mkey,
                            "period": period,
                            "value": float(val),
                            "unit_scale": 1.0,
                            "unit_text": str(unit_name),
                            "currency": curr,
                            "accounting_basis": acc_basis,
                            "taxonomy": taxonomy,
                            "concept": tag,
                            "eps_type": eps_t,
                            "share_basis": sb,
                            "filed": filed_s,
                            "form": form,
                            "accn": accn_s,
                            "is_amended": form.endswith("/A"),
                            "start": start_s or None,
                            "end": end_s or None,
                            "source": "dalton_sec",
                            "citation": f"SEC EDGAR {form} ({ticker.upper()} {tag}, {start_s + '..' if start_s else ''}{end_s}, filed {filed_s or 'unknown'})",
                        }
                        out.append(base_rec)
                        # Ending balance at fiscal year end also equals Q4 ending balance
                        if is_instant and _pkind == "annual":
                            q4_rec = dict(base_rec)
                            q4_rec["period"] = f"4Q{fact_fy % 100:02d}"
                            out.append(q4_rec)
    return out


async def _fetch_default_sec_facts(
    ticker: str,
    *,
    fiscal_year_end_month: int | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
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
        return _extract_facts_from_sec_companyfacts(
            payload,
            ticker=ticker,
            fiscal_year_end_month=fiscal_year_end_month,
        ), None
    except Exception as exc:
        return [], f"SEC EDGAR fetch unavailable: {exc}"


class _HTMLTextExtractor(HTMLParser):
    """Lightweight HTML-to-text extractor preserving table cell/row boundaries."""

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript"):
            self._skip_depth += 1
        elif self._skip_depth == 0:
            if t in ("tr", "p", "div", "br", "li", "h1", "h2", "h3", "h4"):
                self._parts.append("\n")
            elif t in ("td", "th"):
                self._parts.append(" | ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        return "\n".join(ln for ln in lines if ln)


def _extract_html_text(raw_html: str) -> str:
    parser = _HTMLTextExtractor()
    try:
        parser.feed(raw_html)
        parser.close()
        return parser.get_text()
    except Exception:
        return re.sub(r"<[^>]+>", " ", raw_html)


async def _discover_workspace_filing_paths(backend: Any) -> list[str]:
    """Auto-discover uploaded filing files (PDF/HTML/JSON/MD/TXT) when caller omitted ``filing_paths``."""
    aglob = getattr(backend, "aglob_paths", None)
    if not callable(aglob):
        return []
    found: list[str] = []
    seen: set[str] = set()
    for base_dir in ("work/uploads", "data/filings", "filings"):
        try:
            matches = await aglob("*", base_dir)
        except Exception:
            continue
        for raw in matches or ():
            rel = _norm_rel(str(raw))
            low = rel.lower()
            if not rel or rel in seen:
                continue
            if low.endswith((".pdf", ".html", ".htm", ".json", ".md", ".txt")):
                seen.add(rel)
                found.append(rel)
                if len(found) >= 10:
                    return found
    return found


async def _load_workspace_filings(
    backend: Any,
    *,
    filing_paths: Sequence[str] | None = None,
    fiscal_year_end_month: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Load structured facts and raw text snippets from workspace filing files (PDF/HTML/JSON/MD/TXT)."""
    facts: list[dict[str, Any]] = []
    snippets: list[dict[str, str]] = []
    eff_paths = list(filing_paths or ())
    if not eff_paths:
        eff_paths = await _discover_workspace_filing_paths(backend)

    for raw_p in eff_paths:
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
                    facts.extend(
                        _extract_facts_from_sec_companyfacts(
                            doc,
                            ticker=str(doc.get("ticker") or ""),
                            fiscal_year_end_month=fiscal_year_end_month,
                        )
                    )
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
        elif low.endswith((".html", ".htm")):
            txt = await _backend_read_text(backend, rel)
            if txt and txt.strip():
                extracted_html = _extract_html_text(txt)
                if extracted_html:
                    snippets.append({"source": rel, "text": extracted_html[:24000]})
        elif low.endswith((".md", ".txt")):
            txt = await _backend_read_text(backend, rel)
            if txt and txt.strip():
                snippets.append({"source": rel, "text": txt[:24000]})
        elif low.endswith(".pdf"):
            raw_pdf = await _backend_read_bytes(backend, rel)
            if raw_pdf:
                joined = ""
                try:
                    import pypdf  # type: ignore[import-not-found]

                    reader = pypdf.PdfReader(io.BytesIO(raw_pdf))
                    pages = [p.extract_text() or "" for p in reader.pages[:20]]
                    joined = "\n".join(pages).strip()
                except Exception:
                    try:
                        import fitz  # type: ignore[import-not-found]

                        doc_pdf = fitz.open(stream=raw_pdf, filetype="pdf")
                        try:
                            pages = [doc_pdf[i].get_text("text") or "" for i in range(min(20, len(doc_pdf)))]
                            joined = "\n".join(pages).strip()
                        finally:
                            doc_pdf.close()
                    except Exception:
                        logger.debug("PDF text extraction skipped for %s", rel)
                if joined:
                    snippets.append({"source": rel, "text": joined[:24000]})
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


def _is_fact_comparable(cell: Mapping[str, Any], fact: Mapping[str, Any]) -> bool:
    """Return True iff ``fact`` has confirmed comparable currency, accounting basis, and EPS dimensions."""
    model_curr = cell.get("currency")
    fact_curr = fact.get("currency")
    if not model_curr or not fact_curr or model_curr != fact_curr:
        return False

    mb = str(cell.get("accounting_basis") or "statutory").lower()
    fb = str(fact.get("accounting_basis") or "unknown").lower()
    if fb == "unknown":
        return False
    if mb == "non_gaap":
        if fb != "non_gaap":
            return False
    elif mb == "gaap":
        if fb != "gaap":
            return False
    elif mb == "ifrs":
        if fb != "ifrs":
            return False
    else:
        # statutory model row accepts statutory/gaap/ifrs, NEVER non_gaap
        if fb not in ("gaap", "ifrs", "statutory"):
            return False

    if cell.get("per_share"):
        m_eps = cell.get("eps_type")
        f_eps = fact.get("eps_type")
        if not m_eps or not f_eps or m_eps != f_eps:
            return False
        m_sb = cell.get("share_basis")
        f_sb = fact.get("share_basis")
        if not m_sb or not f_sb or m_sb != f_sb:
            return False

    return True


def _select_authoritative_fact(
    comparable: Sequence[dict[str, Any]],
    *,
    model_scale: float,
    per_share: bool,
) -> tuple[dict[str, Any] | None, str | None]:
    """Select the single authoritative fact among comparable candidates.

    - Latest ``filed`` date (and amended ``/A`` form on tie) supersedes earlier filings
      so pre-restatement numbers cannot pass or contaminate the period.
    - If multiple accounting standards (e.g. GAAP + IFRS), scopes, or same-filing values
      disagree beyond tolerance, returns ``(None, ambiguity_reason)`` -> ``MISSING_EVIDENCE``.
    """
    if not comparable:
        return None, None

    bases = {str(f.get("accounting_basis") or "") for f in comparable}
    if len(bases - {"statutory"}) > 1:
        return None, f"存在多个不同披露口径（{', '.join(sorted(bases))}），无法确认唯一可比口径"

    scopes = {str(f.get("scope") or "") for f in comparable if f.get("scope")}
    if len(scopes) > 1:
        return None, f"存在多个不同合并/业务口径（{', '.join(sorted(scopes))}），无法确认唯一可比口径"

    dated = [f for f in comparable if str(f.get("filed") or "").strip()]
    if dated:
        # Latest filing date wins; on same date amended (/A) supersedes original
        best_rank = max(
            (str(f.get("filed") or ""), 1 if f.get("is_amended") else 0)
            for f in dated
        )
        surviving = [
            f
            for f in dated
            if (str(f.get("filed") or ""), 1 if f.get("is_amended") else 0) == best_rank
        ]
    else:
        # No filing dates: if some facts are explicitly marked amended/restated, prefer those
        amended = [f for f in comparable if f.get("is_amended")]
        surviving = amended if amended else list(comparable)

    scaled_vals = [f["value"] * (f["unit_scale"] / model_scale) for f in surviving]
    ref = scaled_vals[0]
    tol = _unit_tolerance(model_scale, ref, per_share=per_share)
    if any(abs(v - ref) > tol for v in scaled_vals[1:]):
        return None, "同一期间存在多个数值不一致的披露事实（疑似重述或口径冲突），无法确认权威数值"
    return surviving[0], None


def _select_same_basis_pair(
    end_facts: Sequence[dict[str, Any]],
    prev_facts: Sequence[dict[str, Any]],
    *,
    cell: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
    """Select an authoritative same-basis ``(end_fact, prev_fact)`` pair for derived-quarter subtraction."""
    end_comp = [f for f in end_facts if _is_fact_comparable(cell, f)]
    prev_comp = [f for f in prev_facts if _is_fact_comparable(cell, f)]
    if not end_comp or not prev_comp:
        if end_facts and prev_facts:
            return None, None, "累计两端披露币种或口径与模型不可比，无法进行拆季核验"
        return None, None, None

    def _basis_key(f: Mapping[str, Any]) -> tuple[str, str, str, str, str, str]:
        return (
            str(f.get("currency") or ""),
            str(f.get("accounting_basis") or ""),
            str(f.get("share_basis") or ""),
            str(f.get("eps_type") or ""),
            str(f.get("taxonomy") or ""),
            str(f.get("scope") or ""),
        )

    end_by_k: dict[tuple[str, str, str, str, str, str], list[dict[str, Any]]] = {}
    prev_by_k: dict[tuple[str, str, str, str, str, str], list[dict[str, Any]]] = {}
    for f in end_comp:
        end_by_k.setdefault(_basis_key(f), []).append(f)
    for f in prev_comp:
        prev_by_k.setdefault(_basis_key(f), []).append(f)

    shared_keys = [k for k in end_by_k if k in prev_by_k]
    if not shared_keys:
        return None, None, "累计两端披露口径或币种不一致，无法做同口径拆季差分"
    if len(shared_keys) > 1:
        return None, None, "累计两端存在多种口径组合，无法确认唯一同口径拆季差分"

    key = shared_keys[0]
    e_cands = end_by_k[key]
    p_cands = prev_by_k[key]

    # When both endpoints carry explicit XBRL concept tags, require a shared concept tag
    e_concepts = {str(f.get("concept")) for f in e_cands if f.get("concept")}
    p_concepts = {str(f.get("concept")) for f in p_cands if f.get("concept")}
    if e_concepts and p_concepts:
        common_concepts = e_concepts & p_concepts
        if not common_concepts:
            return None, None, "累计两端 XBRL 披露科目概念不一致，无法做同口径拆季差分"
        e_cands = [f for f in e_cands if f.get("concept") in common_concepts]
        p_cands = [f for f in p_cands if f.get("concept") in common_concepts]

    model_scale = float(cell["unit_scale"])
    per_share = bool(cell["per_share"])
    end_auth, end_err = _select_authoritative_fact(e_cands, model_scale=model_scale, per_share=per_share)
    if end_auth is None:
        return None, None, end_err or "累计期末事实存在歧义"
    prev_auth, prev_err = _select_authoritative_fact(p_cands, model_scale=model_scale, per_share=per_share)
    if prev_auth is None:
        return None, None, prev_err or "累计前期事实存在歧义"
    return end_auth, prev_auth, None


def _verify_one_cell(
    cell: dict[str, Any],
    fact_index: dict[tuple[str, str], list[dict[str, Any]]],
    *,
    sources_unavailable: list[str],
) -> dict[str, Any]:
    """Deterministically verify one extracted model cell against comparable disclosure facts.

    Strict "never guess" policy: whenever period, currency, accounting basis, or restatement
    comparability cannot be confirmed, records ``MISSING_EVIDENCE`` (neither ``PASS`` nor ``FAIL``).
    """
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

    incomparable_reasons: list[str] = []

    # 1. Cumulative-to-single-quarter derived check when cumulative pairs exist
    if cell["period_kind"] == "quarter" and fy is not None and quarter in (2, 3, 4):
        pair_periods: tuple[str, str] | None = None
        if quarter == 2:
            pair_periods = (f"6M{fy}", f"1Q{fy % 100:02d}")
        elif quarter == 3:
            pair_periods = (f"9M{fy}", f"6M{fy}")
        elif quarter == 4:
            pair_periods = (f"FY{fy}", f"9M{fy}")

        raw_direct = fact_index.get((mkey, period)) or []
        comp_direct = [f for f in raw_direct if _is_fact_comparable(cell, f)]
        if pair_periods is not None and (cell.get("derived_hint") or not comp_direct):
            end_hits = fact_index.get((mkey, pair_periods[0])) or []
            prev_hits = fact_index.get((mkey, pair_periods[1])) or []
            if end_hits and prev_hits:
                end_f, prev_f, pair_err = _select_same_basis_pair(end_hits, prev_hits, cell=cell)
                if end_f is not None and prev_f is not None:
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
                if pair_err:
                    incomparable_reasons.append(pair_err)

    # 2. Direct single-period fact comparison (authoritative comparable fact only; never "any hit passes")
    direct_hits = fact_index.get((mkey, period)) or []
    if direct_hits:
        comparable = [f for f in direct_hits if _is_fact_comparable(cell, f)]
        if not comparable:
            incomparable_reasons.append(
                f"披露事实币种或口径与模型（币种={cell.get('currency') or '未声明'}，口径={cell.get('accounting_basis') or '未知'}）不可比"
            )
        else:
            hit, amb_err = _select_authoritative_fact(
                comparable,
                model_scale=model_scale,
                per_share=per_share,
            )
            if hit is None:
                incomparable_reasons.append(amb_err or "同期间存在冲突披露事实，无法确认唯一可比值")
            else:
                scale_ratio = hit["unit_scale"] / model_scale
                expected = hit["value"] * scale_ratio
                tol = _unit_tolerance(model_scale, expected, per_share=per_share)
                if abs(model_val - expected) <= tol:
                    return _make_item(
                        "PASS",
                        expected_value=round(expected, 6),
                        disclosed_value=hit["value"],
                        disclosed_unit_scale=hit["unit_scale"],
                        check_type="direct",
                        source=hit["citation"],
                        reason=f"与一手披露一致：披露折算值 {expected:,.2f}，模型值 {model_val:,.2f}（来源：{hit['citation']}）",
                    )
                unit_ratio = _is_power_of_ten_mismatch(model_val, expected)
                if unit_ratio is not None:
                    return _make_item(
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
                return _make_item(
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

    # 3. No comparable disclosure evidence -> MISSING_EVIDENCE (never PASS, never FAIL)
    detail_parts: list[str] = []
    if incomparable_reasons:
        detail_parts.append("；".join(dict.fromkeys(incomparable_reasons)))
    if sources_unavailable:
        detail_parts.append(f"不可用来源：{'; '.join(sources_unavailable)}")
    suffix = f"（{'；'.join(detail_parts)}）" if detail_parts else ""
    return _make_item(
        "MISSING_EVIDENCE",
        check_type="derived_quarter_diff" if cell.get("derived_hint") else "direct",
        source="none",
        reason=f"无可比一手披露证据覆盖 {period} 的「{cell['label']}」，记为缺证据而非通过或不通过{suffix}",
    )


async def _fetch_default_research_host_facts(ticker: str) -> tuple[list[dict[str, Any]], str | None]:
    """Fetch structured financial disclosure facts via Everflow research host connector (capability-gated)."""
    if not (
        has_capability(CapabilityId.RESEARCHDATA_BRIDGE) or has_capability(CapabilityId.CN_HK)
    ):
        return [], "research_host capability disabled"
    try:
        from src.dalton.data_map import resolve_researchdata_endpoint_and_token

        url, token = resolve_researchdata_endpoint_and_token()
    except Exception:
        url, token = "", ""
    if not url:
        return [], "研究宿主连接器未配置"

    def _call_bridge_sync() -> list[dict[str, Any]]:
        import urllib.request

        payload = {
            "jsonrpc": "2.0",
            "id": f"model-audit-facts-{ticker}",
            "method": "tools/call",
            "params": {
                "name": "finance",
                "arguments": {
                    "route": "cn-hk" if has_capability(CapabilityId.CN_HK) else "fundamentals",
                    "operation": "financials",
                    "ticker": ticker,
                },
            },
        }
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
            headers["X-Dalton-Bridge-Token"] = token
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            raw = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not isinstance(raw, dict) or raw.get("error"):
            return []
        result = raw.get("result")
        if not isinstance(result, dict) or result.get("isError"):
            return []
        body_obj: Any = result.get("structuredContent")
        if not isinstance(body_obj, Mapping):
            for blk in result.get("content") or ():
                if isinstance(blk, Mapping) and blk.get("type") == "text":
                    try:
                        parsed = json.loads(str(blk.get("text") or "{}"))
                        if isinstance(parsed, Mapping):
                            body_obj = parsed
                            break
                    except Exception:
                        continue
        if not isinstance(body_obj, Mapping):
            return []
        out_facts: list[dict[str, Any]] = []
        for lk in ("facts", "items", "disclosures", "rows"):
            arr = body_obj.get(lk)
            if isinstance(arr, list):
                for item in arr:
                    if isinstance(item, Mapping):
                        rec = dict(item)
                        rec.setdefault("source", "research_host")
                        rec.setdefault("citation", f"研究宿主披露源 ({ticker})")
                        out_facts.append(rec)
        return out_facts

    try:
        facts = await asyncio.to_thread(_call_bridge_sync)
        if not facts:
            return [], "研究宿主连接器未返回可比财务事实"
        return facts, None
    except Exception as exc:
        return [], f"研究宿主连接器不可用({type(exc).__name__})"


_ASSIST_CITATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "metric_key": {"type": "string"},
                    "period": {"type": "string"},
                    "value": {"type": "number"},
                    "unit_scale": {"type": "number"},
                    "unit_text": {"type": "string"},
                    "currency": {"type": "string"},
                    "accounting_basis": {"type": "string"},
                    "share_basis": {"type": "string"},
                    "eps_type": {"type": "string"},
                    "citation": {"type": "string"},
                },
                "required": ["metric_key", "period", "value", "currency", "accounting_basis", "citation"],
            },
        }
    },
    "required": ["facts"],
}


async def _default_assist_extract_facts(
    *,
    ticker: str,
    cells: list[dict[str, Any]],
    snippets: list[dict[str, str]],
    user_id: str | None,
    workspace_id: str | None = None,
    thread_id: str | None = None,
) -> list[dict[str, Any]]:
    """Locate primary-disclosure numbers & citations in uploaded PDF/HTML/text snippets via ``assist_json``."""
    if not user_id or not cells or not snippets:
        return []
    from src.dalton.llm.assist import assist_json

    wanted = [
        {
            "metric_key": c["metric_key"],
            "label": c["label"],
            "period": c["period"],
            "currency": c.get("currency"),
            "accounting_basis": c.get("accounting_basis"),
            "per_share": bool(c.get("per_share")),
            "eps_type": c.get("eps_type"),
            "share_basis": c.get("share_basis"),
        }
        for c in cells[:24]
    ]
    bounded_snippets = [
        {"source": str(s.get("source") or ""), "text": str(s.get("text") or "")[:8000]}
        for s in snippets[:6]
    ]
    instructions = (
        "从给定的财报原文片段中，仅提取明确披露且期间、币种、披露口径完全清晰的历史财务数字与出处引文。"
        "不要做单位换算或加减计算，原样填写原文数值、unit_scale（例如百万填 1000000、千元填 1000、每股填 1）、"
        "currency（USD/CNY/HKD 等）和 accounting_basis（gaap/ifrs/non_gaap）。"
        "原文未明确披露或无法确认期间/币种/口径的项目不要输出。"
    )
    res = await assist_json(
        task="model_audit_citation_extract",
        instructions=instructions,
        payload={"ticker": ticker, "targets": wanted, "snippets": bounded_snippets},
        schema=_ASSIST_CITATION_SCHEMA,
        user_id=user_id,
        role="audit",
        workspace_id=workspace_id,
        thread_id=thread_id,
        timeout_s=45.0,
    )
    if not res.ok or not isinstance(res.data, Mapping):
        return []
    raw_list = res.data.get("facts")
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_list:
        if isinstance(item, Mapping):
            rec = dict(item)
            rec.setdefault("source", "filing_citation")
            out.append(rec)
    return out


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
    model_fy_end = wb_meta.get("fiscal_year_end_month")

    profile_name = resolve_profile().value
    sources_enabled: list[str] = ["workspace_filings", "provenance"]
    sources_used: list[str] = []
    sources_unavailable: list[str] = []
    all_facts: list[dict[str, Any]] = []
    text_snippets: list[dict[str, str]] = []

    # Source 1: Workspace filing files (uploaded PDF/HTML/JSON/MD/TXT)
    ws_facts, ws_snippets = await _load_workspace_filings(
        backend,
        filing_paths=filing_paths,
        fiscal_year_end_month=model_fy_end,
    )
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
                _extract_facts_from_sec_companyfacts(
                    sec_facts,
                    ticker=tk,
                    fiscal_year_end_month=model_fy_end,
                )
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
            fetched_sec, sec_err = await _fetch_default_sec_facts(
                tk,
                fiscal_year_end_month=model_fy_end,
            )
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
        else:
            fetched_rh, rh_err = await _fetch_default_research_host_facts(tk)
            if fetched_rh:
                sources_used.append("research_host")
                all_facts.extend(fetched_rh)
            elif rh_err:
                sources_unavailable.append(rh_err)

    # Citation extraction via assist_json when unstructured filing/provenance snippets exist
    # and structured facts do not yet cover all cells (Python still validates comparability & math!).
    fact_index = _index_structured_facts(all_facts, default_source="primary_disclosure")
    if text_snippets:
        uncovered = [
            c
            for c in cells
            if not any(_is_fact_comparable(c, f) for f in (fact_index.get((c["metric_key"], c["period"])) or ()))
        ]
        if uncovered:
            if assist_fn is not None:
                try:
                    assist_facts = await assist_fn(
                        ticker=tk,
                        cells=uncovered,
                        snippets=text_snippets,
                    )
                    if isinstance(assist_facts, list) and assist_facts:
                        all_facts.extend(f for f in assist_facts if isinstance(f, Mapping))
                        fact_index = _index_structured_facts(all_facts, default_source="filing_citation")
                        sources_used.append("filing_citation")
                except Exception as exc:
                    sources_unavailable.append(f"引文提取不可用({exc})")
            elif user_id:
                try:
                    assist_facts = await _default_assist_extract_facts(
                        ticker=tk,
                        cells=uncovered,
                        snippets=text_snippets,
                        user_id=user_id,
                        workspace_id=workspace_id,
                        thread_id=thread_id,
                    )
                    if assist_facts:
                        all_facts.extend(assist_facts)
                        fact_index = _index_structured_facts(all_facts, default_source="filing_citation")
                        sources_used.append("filing_citation")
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
    try:
        await _backend_write_text(
            backend,
            audit_json_path,
            json.dumps(report, indent=2, ensure_ascii=False) + "\n",
        )
        await _backend_write_text(backend, audit_md_path, audit_md)
    except Exception as exc:
        return {
            "ok": False,
            "error": f"核验报告写回失败：{exc}",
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
        }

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
