"""Server-side citation-based historical number verification for financial models (`check_model_numbers`).

Hint-only verification (never auto-remodels or enters the 2-round fix loop):
Reads the candidate `.xlsx` workbook and `coord_map.json` from the workspace backend via
the real SandboxBackend binary download interface (`adownload_files` / capped download),
extracts touched or newly added historical actuals (or explicit `target_cells` / full
historical scope when expanded / in build mode), reads each cell's model-annotated source
citation (rightmost note column, per-column source row, cell comment, or provenance
records — financial filings, earnings press releases, investor presentations/PPTX,
earnings call transcripts, uploaded files, or web links), and compares the value against
the cited source's original text with deterministic unit conversion and §8 tolerances:

- Found in cited source and within tolerance -> ``MATCH``.
- Found in cited source original text and differs beyond tolerance -> ``POSSIBLE_MISMATCH``
  (hint-only: written to ``model-audit.md/.json``, attached read-only for independent
  review, and listed in ``remaining-issues.md`` with cell, citation, model value, source
  value, and source excerpt for human inspection; never triggers automatic remodeling).
- Everything else (no citation, source cannot be opened, number/period/column/row not
  unambiguously confirmed, unit/currency/accounting basis/segment basis unknown or
  mismatched, or conflict) -> ``MISSING_EVIDENCE``.

SEC structured data (`companyfacts` / XBRL) is used ONLY when a cell's citation is that
SEC periodic report AND period dates are explicitly confirmed, solely to establish
``MATCH``; it never produces ``POSSIBLE_MISMATCH`` on its own.

Segment restatement is verified strictly by column/block basis: both model and source
segment bases must be known and equal (either side unknown or mismatched yields
``MISSING_EVIDENCE``), and overlapping reconciliation rows are skipped from cell-by-cell
verification.

Writes ``<research_dir>/model_dump/model-audit.json`` and ``model-audit.md`` bound to
the live candidate 64-hex ``model_sha256`` and validates write-back success.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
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
if str(_MODEL_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_MODEL_SCRIPTS_DIR))

import model_fingerprint as _model_fingerprint  # type: ignore[import-not-found]  # noqa: E402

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

# Metrics whose GAAP vs Non-GAAP accounting basis MUST be confirmed explicitly on both sides
_BASIS_SENSITIVE_METRICS: frozenset[str] = frozenset(
    {
        "cost_of_revenue",
        "gross_profit",
        "operating_income",
        "net_income",
        "basic_eps",
        "diluted_eps",
    }
)

# Additive flow metrics eligible for cumulative-to-single-quarter arithmetic (Q2=H1-Q1, Q3=9M-H1, Q4=FY-9M)
_ADDITIVE_FLOW_METRICS: frozenset[str] = frozenset(
    {
        "total_revenue",
        "cost_of_revenue",
        "gross_profit",
        "operating_income",
        "net_income",
        "operating_cash_flow",
    }
)

_INSTANT_METRICS: frozenset[str] = frozenset({"cash_and_equivalents"})

# SEC US-GAAP / IFRS XBRL concept tags mapped to normalized metric keys (supplementary cross-check only)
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
    r"^(?:(?P<kind1>H1|1H|H2|2H|6M|9M|YTD)\s*(?:FY)?(?P<y1>\d{2,4})|(?:FY)?(?P<y2>\d{2,4})\s*(?P<kind2>H1|1H|H2|2H|6M|9M|YTD))[AEF]?$",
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
_DATE_RANGE_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})\s*(?:\.\.|to|~|至|—|–|-)\s*(\d{4}-\d{2}-\d{2})",
    re.IGNORECASE,
)
_FILE_PATH_RE = re.compile(
    r"(?:[A-Za-z0-9_.\-/]+/)?[A-Za-z0-9_.\-\u4e00-\u9fff]+\.(?:pdf|html?|pptx?|md|txt|json|csv)\b",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://[^\s<>\"'）)】\]]+", re.IGNORECASE)

# Segment restatement & reconciliation detectors
_SEGMENT_SECTION_RE = re.compile(
    r"(?:segment\s+report|segments?\b|分部报告|分部业绩|业务分部|按分部)",
    re.IGNORECASE,
)
_NON_SEGMENT_SECTION_RE = re.compile(
    r"(?:income\s+statement|balance\s+sheet|cash\s+flow|consolidated\s+statement|利润表|资产负债表|现金流量表)",
    re.IGNORECASE,
)
_RECONCILIATION_ROW_RE = re.compile(
    r"(?:\breconcil(?:e|iation|ing)\b|对账|新旧口径(?:差异|对账|调节)|重述(?:差异|对账|调节)|口径(?:差异|对账|调节))",
    re.IGNORECASE,
)
_NEW_SEGMENT_BASIS_RE = re.compile(
    r"(?:新口径|重述后|重述口径|重述(?!前)|重分类|(?<!pre[\s\-])restated|new\s+(?:segment|basis)|reclassif(?:ied|ication)|reorganized|post[\s\-]?restatement)",
    re.IGNORECASE,
)
_OLD_SEGMENT_BASIS_RE = re.compile(
    r"(?:旧口径|原口径|重述前|原披露|历史口径|old\s+(?:segment|basis)|legacy\s+(?:segment|basis)|pre[\s\-]?restatement|as\s+originally\s+reported|original\s+(?:segment|basis|disclosure)|prior\s+(?:segment|basis))",
    re.IGNORECASE,
)

# Citation source kind detectors
_SEC_CITATION_RE = re.compile(
    r"(?:\b10-[KQ](?:/A)?\b|\b20-F(?:/A)?\b|\b6-K\b|\b40-F(?:/A)?\b|\bSEC\b|\bEDGAR\b|\bXBRL\b|美国证券交易委员会)",
    re.IGNORECASE,
)
_SEC_FORM_EXTRACT_RE = re.compile(r"\b(10-[KQ]|20-F|40-F|6-K)(?:/A)?\b", re.IGNORECASE)
_PRESS_RELEASE_RE = re.compile(
    r"(?:press\s+release|earnings\s+release|earnings\s+announcement|\bPR\b|业绩新闻稿|新闻稿|业绩公告|业绩快报|重述公告|\b8-K\b)",
    re.IGNORECASE,
)
_PRESENTATION_RE = re.compile(
    r"(?:investor\s+presentation|earnings\s+presentation|\bpptx?\b|presentation|slides?|deck|投资者演示|业绩演示|演示文稿|路演)",
    re.IGNORECASE,
)
_TRANSCRIPT_RE = re.compile(
    r"(?:transcript|earnings\s+call|conference\s+call|电话会|业绩会纪要|纪要)",
    re.IGNORECASE,
)
_SOURCE_ROW_LABEL_RE = re.compile(
    r"^(?:source|sources|citation|citations|出处|来源|披露来源|数据来源)$",
    re.IGNORECASE,
)
_NO_CITATION_TOKENS: frozenset[str] = frozenset(
    {"", "-", "--", "—", "n/a", "na", "none", "null", "无", "无出处", "未标注", "tbd"}
)
_NUMBER_TOKEN_RE = re.compile(
    r"[\(（]\s*(?:\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)\s*[\)）]"
    r"|(?<![A-Za-z0-9.])[-−]?\d{1,3}(?:,\d{3})*(?:\.\d+)?(?![A-Za-z0-9.])"
    r"|(?<![A-Za-z0-9.])[-−]?\d+(?:\.\d+)?(?![A-Za-z0-9.])"
)
_SUBSTRING_SAFE_ALIASES: frozenset[str] = frozenset(
    {
        "total revenue",
        "total revenues",
        "total net revenues",
        "营业总收入",
        "总收入",
        "cost of revenue",
        "cost of revenues",
        "cost of sales",
        "营业成本",
        "gross profit",
        "毛利润",
        "operating income",
        "operating profit",
        "income from operations",
        "营业利润",
        "经营利润",
        "net income attributable to ordinary shareholders",
        "net income attributable to common stockholders",
        "net income attributable to shareholders",
        "net income",
        "net profit",
        "归母净利润",
        "净利润",
        "basic earnings per ads",
        "basic epads",
        "basic eps",
        "basic earnings per share",
        "基本每股收益",
        "基本每ads收益",
        "diluted earnings per ads",
        "diluted epads",
        "diluted eps",
        "diluted earnings per share",
        "稀释每股收益",
        "摊薄每股收益",
        "net cash provided by operating activities",
        "operating cash flow",
        "cash flow from operations",
        "经营活动现金流净额",
        "经营现金流",
        "cash and cash equivalents",
        "cash & cash equivalents",
        "现金及现金等价物",
        "期末现金",
    }
)
_ADS_RE = re.compile(r"(?:epads|per[\s_-]*ads|\bads\b|\badr\b|每\s*ads)", re.IGNORECASE)
_ORDINARY_SHARE_RE = re.compile(
    r"(?:per[\s_-]*(?:ordinary[\s_-]*|common[\s_-]*)?share|/shares|\bordinary\b|每普通股|每股)",
    re.IGNORECASE,
)
_NON_GAAP_EXACT_RE = re.compile(
    r"(?:non[\s_\-]?gaap|non[\s_\-]?ifrs|\badjusted\b|\badj\.|非公认|经调整|非国际财务报告)",
    re.IGNORECASE,
)
_IFRS_EXACT_RE = re.compile(r"(?:\bifrs\b|国际财务报告准则)", re.IGNORECASE)
_GAAP_EXACT_RE = re.compile(r"(?:\bus[\s_\-]?gaap\b|\bgaap\b|公认会计准则)", re.IGNORECASE)


def _norm_rel(path: str) -> str:
    clean = str(path or "").strip().replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    return clean.lstrip("/")


def _norm_url(url: str) -> str:
    """Normalize URL strictly for exact-URL comparison (scheme/host lowercase, trim trailing slash on non-root path)."""
    from urllib.parse import urlsplit, urlunsplit

    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        sp = urlsplit(raw)
        scheme = sp.scheme.lower()
        netloc = sp.netloc.lower()
        path = sp.path.rstrip("/") if sp.path and sp.path != "/" else sp.path
        return urlunsplit((scheme, netloc, path, sp.query, ""))
    except Exception:
        return raw.lower().rstrip("/")


def _normalize_metric_key(label: str, *, is_segment: bool = False) -> str:
    raw = re.sub(r"\s+", " ", str(label or "").strip().lower())
    # Strip trailing parentheticals like "(RMB MM)" or "(Restated)" for alias matching
    stripped = re.sub(r"\s*[\(（][^)）]*[\)）]\s*$", "", raw).strip()
    if not is_segment:
        for candidate in (raw, stripped):
            for key, aliases in _METRIC_ALIASES:
                if candidate == key or candidate in aliases:
                    return key
        for key, aliases in _METRIC_ALIASES:
            for alias in aliases:
                if alias in _SUBSTRING_SAFE_ALIASES:
                    # Only match when label starts with the consolidated alias or has no segment prefix
                    if stripped == alias or stripped.startswith(alias + " ") or stripped.startswith(alias + ","):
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

    Delegates to ``model_fingerprint.parse_extended_period_header`` first so historical
    column recognition (including cumulative & segment-basis suffixes) is consistent
    across audit and adjacent comparison without altering P0 fingerprint behavior.
    """
    parsed = _model_fingerprint.parse_extended_period_header(raw)
    if isinstance(parsed, dict):
        kind = str(parsed.get("kind") or "other")
        norm = str(parsed.get("normalized") or "")
        yr = parsed.get("year")
        q_or_m = parsed.get("quarter") if kind == "quarter" else parsed.get("months")
        return norm, kind, (int(yr) if isinstance(yr, int) else None), (int(q_or_m) if isinstance(q_or_m, int) else None)

    s = str(raw or "").strip()
    if not s:
        return "", "other", None, None
    s_clean = re.sub(r"\s+", "", s).upper()
    m_cum = _PERIOD_CUM_RE.match(s_clean)
    if m_cum:
        kind_raw = (m_cum.group("kind1") or m_cum.group("kind2") or "").upper()
        y = _expand_year(m_cum.group("y1") or m_cum.group("y2") or "0")
        if kind_raw in ("H1", "1H", "6M"):
            return f"6M{y}", "cumulative", y, 6
        if kind_raw == "9M":
            return f"9M{y}", "cumulative", y, 9
        if kind_raw in ("H2", "2H"):
            return f"2H{y}", "cumulative", y, 6
        return f"YTD{y}", "cumulative", y, None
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
    parsed = _model_fingerprint.parse_extended_period_header(raw)
    if isinstance(parsed, dict):
        return bool(parsed.get("is_forecast"))
    s = str(raw or "").strip().upper()
    return bool(s) and (s.endswith("E") or s.endswith("F") or "EST" in s)


def _parse_unit_scale(unit_text: str | None, raw_scale: Any = None) -> tuple[float | None, bool]:
    """Return ``(unit_scale, is_explicit)``. Never guesses a monetary scale if absent."""
    if isinstance(raw_scale, (int, float)) and not isinstance(raw_scale, bool) and float(raw_scale) > 0:
        return float(raw_scale), True
    txt = str(unit_text or "").strip().lower()
    if not txt:
        return None, False
    if any(k in txt for k in ("billion", "bn", "十亿", "rmb b", "cny b", "usd b", "hkd b")):
        return 1e9, True
    if any(k in txt for k in ("亿元", "亿美元", "亿港元", "亿港币", "亿人民币", "亿", "hundred million", "hundreds of millions")):
        return 1e8, True
    if any(k in txt for k in ("million", "mm", "mn", "百万", "rmb m", "cny m", "usd m", "hkd m")):
        return 1e6, True
    if any(k in txt for k in ("万", "10k")):
        return 1e4, True
    if any(k in txt for k in ("thousand", "千元", "千美元", "'000", "000s", "in thousands", "rmb k", "cny k", "usd k")):
        return 1e3, True
    if any(k in txt for k in ("per share", "per ads", "/shares", "每股", "每ads", "元/股", "raw", "exact", "元")):
        return 1.0, True
    return None, False


def _is_per_share_metric(metric_key: str, label: str = "") -> bool:
    low = f"{metric_key} {label}".lower()
    return any(k in low for k in ("eps", "epads", "per share", "per ads", "每股", "每ads"))


def _is_ratio_metric(metric_key: str, label: str = "", num_fmt: str = "") -> bool:
    if "%" in str(num_fmt or ""):
        return True
    low = f"{metric_key} {label}".lower()
    return any(k in low for k in ("margin", "rate", "ratio", "yoy", "qoq", "growth", "增速", "利润率", "占比"))


def _is_non_monetary_kpi(metric_key: str, label: str = "", unit_text: str = "") -> bool:
    low = f"{metric_key} {label} {unit_text}".lower()
    return any(
        tok in low
        for tok in (
            "mau",
            "dau",
            "users",
            "buyers",
            "subscribers",
            "members",
            "orders",
            "deliveries",
            "vehicles",
            "stores",
            "merchants",
            "headcount",
            "employees",
            "活跃用户",
            "用户数",
            "订单量",
            "门店数",
            "交付量",
            "会员数",
        )
    )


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


def _parse_coord(coord: str) -> tuple[str, int] | None:
    m = _COORD_RE.match(str(coord or "").strip())
    if not m:
        return None
    return m.group(1).upper(), int(m.group(2))


def _normalize_currency(raw: Any) -> str | None:
    """Normalize explicit currency token. Never guesses USD from bare ``$``."""
    s = str(raw or "").strip()
    if not s:
        return None
    head = s.split("/", 1)[0].strip()
    low = head.lower()
    if re.search(r"(?:^|[^a-z])(hkd|hk\$)(?:$|[^a-z])", low) or "港元" in head or "港币" in head:
        return "HKD"
    if re.search(r"(?:^|[^a-z])(usd|us\$)(?:$|[^a-z])", low) or "美元" in head or "美金" in head:
        return "USD"
    if re.search(r"(?:^|[^a-z])(rmb|cny|renminbi)(?:$|[^a-z])", low) or "人民币" in head:
        return "CNY"
    if re.search(r"(?:^|[^a-z])(eur|euro)(?:$|[^a-z])", low) or "€" in head or "欧元" in head:
        return "EUR"
    if re.search(r"(?:^|[^a-z])(gbp)(?:$|[^a-z])", low) or "£" in head or "英镑" in head:
        return "GBP"
    if re.search(r"(?:^|[^a-z])(jpy|yen)(?:$|[^a-z])", low) or "日元" in head:
        return "JPY"
    if re.search(r"(?:^|[^a-z])(cad|c\$|aud|a\$|sgd|s\$|ntd|twd)(?:$|[^a-z])", low):
        m_ccy = re.search(r"(?:^|[^a-z])(cad|aud|sgd|ntd|twd)(?:$|[^a-z])", low)
        if m_ccy:
            return m_ccy.group(1).upper()
        if "c$" in low:
            return "CAD"
        if "a$" in low:
            return "AUD"
        if "s$" in low:
            return "SGD"
    # Chinese RMB-denominated scale nouns (when not paired with 美元/港元/欧元/英镑/日元 above)
    if any(tok in head for tok in ("亿元", "百万元", "千元", "万元")):
        return "CNY"
    return None


def _normalize_accounting_basis(
    raw: Any = None,
    *,
    taxonomy: str | None = None,
    default: str = "unknown",
) -> str:
    """Normalize disclosure accounting basis strictly without substring collisions or guessing.

    Returns ``non_gaap`` | ``gaap`` | ``ifrs`` | ``statutory`` | ``unknown``.
    ``non_gaap`` is checked FIRST so it never collides with ``gaap``.
    """
    txt = str(raw or "").strip()
    low = txt.lower()
    if low == "non_gaap" or _NON_GAAP_EXACT_RE.search(txt):
        return "non_gaap"
    tax = str(taxonomy or "").strip().lower()
    if tax == "ifrs-full" or low == "ifrs" or _IFRS_EXACT_RE.search(txt):
        return "ifrs"
    if tax == "us-gaap" or low == "gaap" or _GAAP_EXACT_RE.search(txt):
        return "gaap"
    if low in ("statutory", "reported", "as_reported", "法定", "法定口径"):
        return "statutory"
    return default


def _detect_segment_basis(text: str | None) -> str | None:
    """Return ``new_restated`` | ``old_original`` | ``None`` from explicit segment basis wording."""
    s = str(text or "").strip()
    if not s:
        return None
    has_old = bool(_OLD_SEGMENT_BASIS_RE.search(s))
    has_new = bool(_NEW_SEGMENT_BASIS_RE.search(s))
    if has_old and not has_new:
        return "old_original"
    if has_new and not has_old:
        return "new_restated"
    return None


def _detect_eps_type(metric_key: str, label: str = "") -> str | None:
    """Return ``basic`` | ``diluted`` | ``None`` for EPS metrics."""
    low = f"{metric_key} {label}".lower()
    if not _is_per_share_metric(metric_key, label):
        return None
    has_basic = ("basic" in low) or ("基本" in low)
    has_diluted = ("diluted" in low) or ("稀释" in low) or ("摊薄" in low)
    if has_basic and not has_diluted:
        return "basic"
    if has_diluted and not has_basic:
        return "diluted"
    if metric_key == "basic_eps" and not has_diluted:
        return "basic"
    if metric_key == "diluted_eps" and has_diluted and not has_basic:
        return "diluted"
    return None


def _detect_share_basis(label: str = "", unit_text: str = "", explicit: Any = None) -> str | None:
    """Return ``ads`` | ``ordinary`` | ``None`` for per-share metrics using word boundaries."""
    combined = f"{explicit or ''} {label} {unit_text}"
    if _ADS_RE.search(combined):
        return "ads"
    if _ORDINARY_SHARE_RE.search(combined):
        return "ordinary"
    return None


def _detect_fy_end_month_from_text(text: str) -> int | None:
    """Parse an EXPLICIT fiscal-year-end declaration (e.g., 'FY ends Mar'). Never guesses."""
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
    """Snap early-month 52/53-week retail calendar end dates (day 1..6) to the prior month."""
    if dt.day <= 6:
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
    """Deterministically map explicit ``start``/``end`` and explicit ``fy_end_month`` to period."""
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

    if not start_s or len(start_s) < 10:
        return None
    try:
        d0 = datetime.fromisoformat(start_s[:10])
    except ValueError:
        return None
    span_days = (d1 - d0).days
    if span_days <= 0:
        return None

    if 75 <= span_days <= 105:
        if months_into_fy in (3, 6, 9, 12):
            q = months_into_fy // 3
            return f"{q}Q{fact_fy % 100:02d}", "quarter", fact_fy, q
        return None
    if 165 <= span_days <= 198:
        if months_into_fy == 6:
            return f"6M{fact_fy}", "cumulative", fact_fy, 6
        return None
    if 255 <= span_days <= 290:
        if months_into_fy == 9:
            return f"9M{fact_fy}", "cumulative", fact_fy, 9
        return None
    if 345 <= span_days <= 385:
        if months_into_fy == 12:
            return f"FY{fact_fy}", "annual", fact_fy, None
        return None
    return None


def _parse_citation_spec(
    raw_note: str,
    *,
    col_basis_hint: str | None = None,
    row_basis_hint: str | None = None,
    section_basis_hint: str | None = None,
) -> dict[str, Any]:
    """Parse a cell's annotated source note into a structured citation specification."""
    clean = str(raw_note or "").strip()
    stripped = re.sub(r"^[<＜\s]+", "", clean).strip()
    low = stripped.lower()
    has_citation = bool(stripped) and low not in _NO_CITATION_TOKENS

    urls = [u.rstrip(".,;。；）)】]") for u in _URL_RE.findall(stripped)]
    # Remove URLs before extracting local file paths so URL suffixes aren't misread as files
    without_urls = _URL_RE.sub(" ", stripped)
    paths = [_norm_rel(p) for p in _FILE_PATH_RE.findall(without_urls) if _norm_rel(p)]
    paths = list(dict.fromkeys(paths))

    explicit_start: str | None = None
    explicit_end: str | None = None
    m_dr = _DATE_RANGE_RE.search(stripped)
    if m_dr:
        explicit_start, explicit_end = m_dr.group(1), m_dr.group(2)

    if not has_citation:
        source_kind = "none"
    elif _PRESENTATION_RE.search(stripped) or any(p.lower().endswith((".ppt", ".pptx")) for p in paths):
        source_kind = "presentation"
    elif _PRESS_RELEASE_RE.search(stripped):
        source_kind = "press_release"
    elif _TRANSCRIPT_RE.search(stripped):
        source_kind = "transcript"
    elif _SEC_CITATION_RE.search(stripped):
        source_kind = "sec_filing"
    elif urls:
        source_kind = "web_url"
    elif paths:
        source_kind = "uploaded_file"
    else:
        source_kind = "other_disclosure"

    note_seg_basis = _detect_segment_basis(stripped)
    # Column basis takes precedence over a shared row-level note listing both old & restated sources.
    eff_seg_basis = col_basis_hint or row_basis_hint or note_seg_basis or section_basis_hint
    note_scale, note_scale_exp = _parse_unit_scale(stripped)
    note_currency = _normalize_currency(stripped)
    sec_forms = sorted({m.group(1).upper() for m in _SEC_FORM_EXTRACT_RE.finditer(stripped)})

    return {
        "raw_note": clean,
        "stripped_note": stripped,
        "has_citation": has_citation,
        "source_kind": source_kind,
        "referenced_paths": paths,
        "referenced_urls": urls,
        "explicit_start": explicit_start,
        "explicit_end": explicit_end,
        "sec_forms": sec_forms,
        "segment_basis": eff_seg_basis,
        "note_unit_scale": note_scale if note_scale_exp else None,
        "note_currency": note_currency,
    }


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

            def _read_local_bytes(path: Path) -> bytes | None:
                if not path.is_file():
                    return None
                try:
                    return path.read_bytes()
                except OSError:
                    return None

            raw_local = await asyncio.to_thread(_read_local_bytes, local_p)
            if raw_local is not None:
                return raw_local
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
    target_cells: Sequence[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Extract target historical actual cells with source citations, basis, and segment metadata."""
    wb_val = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True)
    wb_f = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
    try:
        tk = ticker.strip().upper()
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

        # Explicit target_cells (e.g. actual changed historical coordinates from adjacent probe)
        explicit_target_by_sheet: dict[str, set[str]] = {}
        explicit_target_any: set[str] = set()
        for raw_tc in list(target_cells or ()):
            s_tc = str(raw_tc or "").strip()
            if not s_tc or s_tc.startswith("<"):
                continue
            if "!" in s_tc:
                sh_part, c_part = s_tc.split("!", 1)
                sh_clean = sh_part.strip().strip("'")
                c_clean = c_part.strip().upper()
                if sh_clean and c_clean:
                    explicit_target_by_sheet.setdefault(sh_clean, set()).add(c_clean)
                    if sh_clean in wb_val.sheetnames and sh_clean not in target_sheets:
                        target_sheets.append(sh_clean)
            else:
                explicit_target_any.add(s_tc.upper())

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
        # Merge explicit target_cells so actual changed historical cells are ALWAYS covered
        for sh_t, coords_t in explicit_target_by_sheet.items():
            cm_touched_by_sheet.setdefault(sh_t, set()).update(coords_t)
        if explicit_target_any:
            for sh_t in target_sheets:
                cm_touched_by_sheet.setdefault(sh_t, set()).update(explicit_target_any)

        cm_rollover_cols: dict[str, set[str]] = {}
        for key in ("rollover_actual_cols", "added_period_cols"):
            raw_map = cm.get(key)
            if isinstance(raw_map, dict):
                for sh, cols in raw_map.items():
                    if isinstance(cols, list):
                        cm_rollover_cols.setdefault(str(sh), set()).update(
                            str(c).strip().upper() for c in cols if str(c).strip()
                        )
        cm_source_notes = cm.get("source_notes") if isinstance(cm.get("source_notes"), Mapping) else {}

        has_scoped_edits = (
            any(cm_touched_by_sheet.values())
            or any(cm_rollover_cols.values())
        )
        eff_mode = mode if mode in ("build", "update") else ("update" if has_scoped_edits else "build")

        extracted: list[dict[str, Any]] = []
        detected_fy_end_month: int | None = None
        unrecognized_columns: list[str] = []
        skipped_reconciliation_rows: list[str] = []
        scope_expanded = False
        workbook_meta: dict[str, Any] = {
            "target_sheets": target_sheets,
            "mode": eff_mode,
            "fiscal_year_end_month": None,
            "unrecognized_columns": unrecognized_columns,
            "skipped_reconciliation_rows": skipped_reconciliation_rows,
            "scope_expanded": False,
        }

        for sh in target_sheets:
            if sh not in wb_val.sheetnames:
                continue
            ws_v = wb_val[sh]
            ws_f = wb_f[sh]

            # Detect unit text, currency, accounting basis hint, and EXPLICIT fiscal year end month
            unit_text = ""
            sheet_fy_end_month: int | None = None
            sheet_basis_hint = "unknown"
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
                    if sheet_basis_hint == "unknown":
                        hb = _normalize_accounting_basis(s_u, default="unknown")
                        if hb in ("gaap", "ifrs", "non_gaap", "statutory"):
                            sheet_basis_hint = hb
            if sheet_fy_end_month is not None and detected_fy_end_month is None:
                detected_fy_end_month = sheet_fy_end_month
                workbook_meta["fiscal_year_end_month"] = detected_fy_end_month
            sheet_unit_scale, sheet_scale_explicit = _parse_unit_scale(unit_text)
            sheet_currency = _normalize_currency(unit_text)

            # Detect period header row (row 1..6 with the most recognizable period headers via parse_extended_period_header)
            best_hdr_row = 1
            best_period_cols: dict[int, dict[str, Any]] = {}
            for r_h in range(1, min(7, ws_v.max_row + 1)):
                found_cols: dict[int, dict[str, Any]] = {}
                for c_h in range(2, ws_v.max_column + 1):
                    raw_h = ws_v.cell(r_h, c_h).value
                    if raw_h is None:
                        continue
                    parsed_h = _model_fingerprint.parse_extended_period_header(raw_h)
                    if isinstance(parsed_h, dict) and parsed_h.get("kind") in ("quarter", "annual", "cumulative"):
                        col_l = openpyxl.utils.get_column_letter(c_h)
                        p_kind = str(parsed_h["kind"])
                        p_q = parsed_h.get("quarter") if p_kind == "quarter" else parsed_h.get("months")
                        found_cols[c_h] = {
                            "col": col_l,
                            "col_idx": c_h,
                            "raw": str(raw_h).strip(),
                            "period": str(parsed_h["normalized"]),
                            "period_kind": p_kind,
                            "fy": parsed_h.get("year"),
                            "quarter": p_q,
                            "is_forecast": bool(parsed_h.get("is_forecast")),
                            "basis_note": parsed_h.get("basis_note"),
                        }
                if len(found_cols) > len(best_period_cols):
                    best_period_cols = found_cols
                    best_hdr_row = r_h

            if not best_period_cols:
                continue

            min_p_col = min(best_period_cols.keys())
            max_p_col = max(best_period_cols.keys())

            # Detect rightmost note column (scan right-to-left so intermediate custom columns do not shadow Notes)
            note_col_idx: int | None = None
            for c_n in range(ws_v.max_column, max_p_col, -1):
                hdr_v = str(ws_v.cell(best_hdr_row, c_n).value or "").strip().lower()
                if any(k in hdr_v for k in ("note", "source", "comment", "备注", "来源", "出处")):
                    note_col_idx = c_n
                    break
            if note_col_idx is None and ws_v.max_column > max_p_col:
                note_col_idx = ws_v.max_column

            # Record unrecognized non-empty columns in header row (informational note, never errors)
            for c_u in range(min_p_col, ws_v.max_column + 1):
                if c_u in best_period_cols or c_u == note_col_idx:
                    continue
                raw_hdr = ws_v.cell(best_hdr_row, c_u).value
                if raw_hdr is not None and str(raw_hdr).strip():
                    col_l = openpyxl.utils.get_column_letter(c_u)
                    unrecognized_columns.append(f"{sh}!{col_l} ({str(raw_hdr).strip()})")

            # Detect optional per-column source note row and per-column segment basis row
            col_source_notes: dict[int, str] = {}
            col_seg_basis: dict[int, str] = {}
            for c_idx, pinfo in best_period_cols.items():
                cb = _detect_segment_basis(pinfo.get("basis_note") or pinfo.get("raw"))
                if cb:
                    col_seg_basis[c_idx] = cb
            for r_aux in range(1, ws_v.max_row + 1):
                if r_aux == best_hdr_row:
                    continue
                lbl_aux = " ".join(
                    str(ws_v.cell(r_aux, c_l).value).strip()
                    for c_l in range(1, min(5, min_p_col))
                    if isinstance(ws_v.cell(r_aux, c_l).value, str) and ws_v.cell(r_aux, c_l).value.strip()
                ).strip()
                if _SOURCE_ROW_LABEL_RE.match(lbl_aux):
                    for c_idx in best_period_cols:
                        sv = ws_v.cell(r_aux, c_idx).value
                        if sv is not None and str(sv).strip():
                            col_source_notes[c_idx] = str(sv).strip()
                elif r_aux in (best_hdr_row - 1, best_hdr_row + 1):
                    for c_idx in best_period_cols:
                        bv = ws_v.cell(r_aux, c_idx).value
                        if isinstance(bv, str) and bv.strip():
                            cb = _detect_segment_basis(bv)
                            if cb and c_idx not in col_seg_basis:
                                col_seg_basis[c_idx] = cb

            # Historical columns: all actual periods recognized by parse_period_header (annual, quarter, cumulative)
            hist_cols = {
                c_idx: info
                for c_idx, info in best_period_cols.items()
                if not info["is_forecast"]
            }
            if not hist_cols:
                continue

            def _select_full_hist() -> dict[int, dict[str, Any]]:
                # Cover all historical columns (never drop earlier changed historical periods)
                return dict(hist_cols)

            used_scoped_filter = False
            if eff_mode == "update" and has_scoped_edits:
                scoped_coords = cm_touched_by_sheet.get(sh, set())
                scoped_col_letters = set(cm_rollover_cols.get(sh, set()))
                for coord_s in scoped_coords:
                    parsed = _parse_coord(coord_s)
                    if parsed is not None:
                        scoped_col_letters.add(parsed[0])
                selected_hist_cols = {
                    c_idx: info
                    for c_idx, info in hist_cols.items()
                    if info["col"] in scoped_col_letters
                }
                if selected_hist_cols:
                    used_scoped_filter = True
                else:
                    # Forecast-only coord_map when audit was invoked (e.g., invalidated prior audit):
                    # expand to full historical scope rather than writing a 0-cell report.
                    selected_hist_cols = _select_full_hist()
                    scope_expanded = True
                    workbook_meta["scope_expanded"] = True
            else:
                selected_hist_cols = _select_full_hist()

            if not selected_hist_cols:
                continue

            scoped_coords_sh = cm_touched_by_sheet.get(sh, set()) if used_scoped_filter else set()
            current_section_basis = sheet_basis_hint
            in_segment_section = False
            current_segment_basis: str | None = None

            for r in range(best_hdr_row + 1, ws_v.max_row + 1):
                label_parts = []
                for c_lbl in range(1, min(5, min_p_col)):
                    lv = ws_v.cell(r, c_lbl).value
                    if isinstance(lv, str) and lv.strip():
                        label_parts.append(lv.strip())
                label = " ".join(label_parts).strip()
                if not label or _SOURCE_ROW_LABEL_RE.match(label):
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
                    elif _NON_SEGMENT_SECTION_RE.search(label):
                        current_section_basis = sheet_basis_hint
                    if _SEGMENT_SECTION_RE.search(label):
                        in_segment_section = True
                        sb = _detect_segment_basis(label)
                        if sb:
                            current_segment_basis = sb
                    elif _NON_SEGMENT_SECTION_RE.search(label):
                        in_segment_section = False
                        current_segment_basis = None
                    else:
                        sb = _detect_segment_basis(label)
                        if sb:
                            current_segment_basis = sb
                    continue

                # Overlapping reconciliation rows do not participate in cell-by-cell verification
                if _RECONCILIATION_ROW_RE.search(label):
                    skipped_reconciliation_rows.append(f"{sh}!row{r} ({label})")
                    continue

                row_seg_basis = _detect_segment_basis(label)
                row_is_seg = bool(in_segment_section or row_seg_basis)
                mkey = _normalize_metric_key(label, is_segment=row_is_seg)
                row_note_text = ""
                if note_col_idx is not None:
                    nv = ws_v.cell(r, note_col_idx).value
                    if nv is not None:
                        row_note_text = str(nv).strip()

                # In build/expanded mode, check core metrics, segment rows, or any row with explicit citation
                if not used_scoped_filter:
                    has_any_cite = bool(row_note_text) or bool(col_source_notes)
                    if mkey not in {k for k, _ in _METRIC_ALIASES} and not row_is_seg and not has_any_cite:
                        continue

                row_currency = _normalize_currency(label) or sheet_currency
                row_scale_override, row_scale_exp = _parse_unit_scale(label)
                row_basis = _normalize_accounting_basis(
                    f"{label} {row_note_text}",
                    default=current_section_basis,
                )
                per_share = _is_per_share_metric(mkey, label)
                non_monetary = _is_non_monetary_kpi(mkey, label, unit_text)
                eps_type = _detect_eps_type(mkey, label) if per_share else None
                share_basis = _detect_share_basis(label, f"{unit_text} {row_note_text}") if per_share else None

                for c_idx, pinfo in sorted(selected_hist_cols.items()):
                    coord = f"{pinfo['col']}{r}"
                    if used_scoped_filter and scoped_coords_sh and pinfo["col"] not in cm_rollover_cols.get(sh, set()):
                        if coord not in scoped_coords_sh:
                            continue
                    cell_v = ws_v.cell(r, c_idx)
                    cell_f = ws_f.cell(r, c_idx)
                    val = cell_v.value
                    raw_f = cell_f.value
                    if isinstance(val, bool) or not isinstance(val, (int, float)):
                        if not isinstance(raw_f, bool) and isinstance(raw_f, (int, float)):
                            val = raw_f
                        else:
                            continue
                    num_fmt = str(cell_f.number_format or "")
                    if _is_ratio_metric(mkey, label, num_fmt):
                        continue
                    formula_str = str(raw_f) if isinstance(raw_f, str) and raw_f.startswith("=") else None

                    # Assemble cell citation note: cell coord_map note > cell comment > col source row + row note
                    cm_note = str(cm_source_notes.get(f"{sh}!{coord}") or cm_source_notes.get(coord) or "").strip()
                    comment_txt = str(cell_f.comment.text).strip() if getattr(cell_f, "comment", None) else ""
                    col_note = col_source_notes.get(c_idx, "")
                    # Combine without duplicating identical strings
                    note_parts = [p for p in (cm_note, comment_txt, col_note, row_note_text) if p]
                    combined_note = " ; ".join(dict.fromkeys(note_parts))

                    cite_spec = _parse_citation_spec(
                        combined_note,
                        col_basis_hint=col_seg_basis.get(c_idx),
                        row_basis_hint=row_seg_basis,
                        section_basis_hint=current_segment_basis if in_segment_section else None,
                    )

                    if per_share:
                        cell_scale: float | None = 1.0
                        cell_scale_explicit = True
                    elif row_scale_exp and row_scale_override is not None:
                        cell_scale = row_scale_override
                        cell_scale_explicit = True
                    elif sheet_scale_explicit and sheet_unit_scale is not None:
                        cell_scale = sheet_unit_scale
                        cell_scale_explicit = True
                    else:
                        cell_scale = None
                        cell_scale_explicit = False

                    eff_currency = row_currency or cite_spec.get("note_currency")
                    eff_row_basis = _normalize_accounting_basis(
                        combined_note,
                        default=row_basis,
                    )
                    is_derived = bool(
                        pinfo["period_kind"] == "quarter"
                        and pinfo["quarter"] in (2, 3, 4)
                        and (_DERIVED_NOTE_RE.search(combined_note) or _DERIVED_NOTE_RE.search(label))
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
                            "unit_scale_explicit": cell_scale_explicit,
                            "unit_text": unit_text,
                            "currency": eff_currency,
                            "accounting_basis": eff_row_basis,
                            "per_share": per_share,
                            "non_monetary": non_monetary,
                            "eps_type": eps_type,
                            "share_basis": share_basis,
                            "note": combined_note,
                            "citation": cite_spec,
                            "in_segment_section": in_segment_section or bool(cite_spec.get("segment_basis")),
                            "segment_basis": cite_spec.get("segment_basis"),
                            "derived_hint": is_derived,
                            "sheet_fy_end_month": sheet_fy_end_month,
                        }
                    )

        workbook_meta["scope_expanded"] = scope_expanded
        return extracted, workbook_meta
    finally:
        wb_val.close()
        wb_f.close()


def _normalize_structured_fact(
    entry: Mapping[str, Any],
    *,
    default_source: str,
    default_citation: str = "",
    doc_segment_basis: str | None = None,
) -> dict[str, Any] | None:
    """Normalize one structured disclosure fact without defaulting unknown basis or bare `$`."""
    raw_val = entry.get("value")
    if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
        return None
    raw_metric = entry.get("metric_key") or entry.get("metric") or entry.get("label") or entry.get("concept") or ""
    mkey = _normalize_metric_key(str(raw_metric))
    raw_period = entry.get("period") or entry.get("fiscal_period") or ""
    norm_p, p_kind, p_fy, p_q = _normalize_period(raw_period)
    if not norm_p or p_kind == "other":
        return None

    unit_text = str(entry.get("unit_text") or entry.get("unit") or "")
    per_share = _is_per_share_metric(mkey, str(raw_metric))
    unit_scale, scale_exp = _parse_unit_scale(unit_text, entry.get("unit_scale"))
    if per_share and not scale_exp:
        unit_scale, scale_exp = 1.0, True

    currency = _normalize_currency(entry.get("currency")) or _normalize_currency(unit_text)
    taxonomy = str(entry.get("taxonomy") or "").strip().lower() or None
    raw_basis = entry.get("accounting_basis") or entry.get("basis") or entry.get("standard") or ""
    acc_basis = _normalize_accounting_basis(
        raw_basis or str(raw_metric),
        taxonomy=taxonomy,
        default="unknown",
    )
    # Never default unlabeled facts to "statutory"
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
    citation = str(entry.get("citation") or entry.get("filing") or default_citation or entry.get("source") or default_source)
    explicit_seg_basis = (
        str(entry.get("segment_basis") or "").strip().lower() or None
    )
    if explicit_seg_basis not in ("new_restated", "old_original"):
        explicit_seg_basis = (
            _detect_segment_basis(
                f"{entry.get('segment_basis') or ''} {entry.get('scope') or ''} {raw_metric} {citation}"
            )
            or doc_segment_basis
        )
    if entry.get("restated") is True and explicit_seg_basis is None:
        explicit_seg_basis = "new_restated"

    return {
        "metric_key": mkey,
        "label": str(entry.get("label") or raw_metric),
        "period": norm_p,
        "period_kind": p_kind,
        "fy": p_fy,
        "quarter": p_q,
        "value": float(raw_val),
        "unit_scale": unit_scale,
        "unit_scale_explicit": scale_exp,
        "unit_text": unit_text,
        "currency": currency,
        "accounting_basis": acc_basis,
        "segment_basis": explicit_seg_basis,
        "scope": str(entry.get("scope") or entry.get("basis_scope") or "").strip().lower() or None,
        "taxonomy": taxonomy,
        "concept": str(entry.get("concept") or "").strip() or None,
        "eps_type": eps_type,
        "share_basis": share_basis,
        "start": str(entry.get("start") or "").strip()[:10] or None,
        "end": str(entry.get("end") or "").strip()[:10] or None,
        "source": str(entry.get("source") or default_source),
        "citation": citation,
        "quote": str(entry.get("quote") or "").strip(),
        "form": str(entry.get("form") or "").strip().upper() or None,
        "url": str(entry.get("url") or entry.get("filing_url") or "").strip() or None,
        "doc_id": str(entry.get("doc_id") or entry.get("id") or "").strip() or None,
        "path": _norm_rel(str(entry.get("path"))) if entry.get("path") else None,
    }


def _extract_facts_from_sec_companyfacts(
    sec_payload: Mapping[str, Any],
    *,
    ticker: str,
    fiscal_year_end_month: int | None = None,
) -> list[dict[str, Any]]:
    """Extract SEC EDGAR companyfacts strictly when period start/end dates are explicit.

    NEVER infers fiscal year end month and NEVER defaults ``fy_end_month`` to 12.
    """
    if not isinstance(sec_payload, Mapping):
        return []
    if isinstance(sec_payload.get("facts_list"), list):
        return [
            f
            for item in sec_payload["facts_list"]
            if isinstance(item, Mapping)
            and (f := _normalize_structured_fact(item, default_source="dalton_sec")) is not None
        ]
    if isinstance(sec_payload.get("items"), list):
        return [
            f
            for item in sec_payload["items"]
            if isinstance(item, Mapping)
            and (f := _normalize_structured_fact(item, default_source="dalton_sec")) is not None
        ]

    facts_root = sec_payload.get("facts")
    if not isinstance(facts_root, Mapping):
        return []

    payload_fy_end = sec_payload.get("fiscal_year_end_month")
    eff_fy_end: int | None = None
    if isinstance(payload_fy_end, int) and 1 <= payload_fy_end <= 12:
        eff_fy_end = payload_fy_end
    elif isinstance(fiscal_year_end_month, int) and 1 <= fiscal_year_end_month <= 12:
        eff_fy_end = fiscal_year_end_month
    # When neither payload nor workbook declares an explicit FY end month, we still
    # preserve raw start/end facts for cells carrying explicit start..end dates,
    # without guessing period labels or defaulting eff_fy_end = 12.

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
                        if not end_s or (not is_instant and not start_s):
                            continue

                        period = ""
                        pkind = "other"
                        fact_fy: int | None = None
                        pq: int | None = None
                        if eff_fy_end is not None:
                            derived_p = _fiscal_period_from_dates(
                                start_s=start_s or None,
                                end_s=end_s or None,
                                fy_end_month=eff_fy_end,
                                is_instant=is_instant,
                            )
                            if derived_p is not None:
                                period, pkind, fact_fy, pq = derived_p

                        form = str(row.get("form") or "SEC").upper()
                        filed_s = str(row.get("filed") or "").strip()[:10]
                        base_rec = {
                            "metric_key": mkey,
                            "label": tag,
                            "period": period,
                            "period_kind": pkind,
                            "fy": fact_fy,
                            "quarter": pq,
                            "value": float(val),
                            "unit_scale": 1.0,
                            "unit_scale_explicit": True,
                            "unit_text": str(unit_name),
                            "currency": curr,
                            "accounting_basis": acc_basis,
                            "segment_basis": None,
                            "scope": None,
                            "taxonomy": taxonomy,
                            "concept": tag,
                            "eps_type": eps_t,
                            "share_basis": sb,
                            "start": start_s or None,
                            "end": end_s or None,
                            "source": "dalton_sec",
                            "form": form,
                            "citation": f"SEC EDGAR {form} ({ticker.upper()} {tag}, {start_s + '..' if start_s else ''}{end_s}, filed {filed_s or 'unknown'})",
                            "quote": "",
                        }
                        out.append(base_rec)
                        if is_instant and pkind == "annual" and fact_fy is not None:
                            q4_rec = dict(base_rec)
                            q4_rec["period"] = f"4Q{fact_fy % 100:02d}"
                            q4_rec["period_kind"] = "quarter"
                            q4_rec["quarter"] = 4
                            out.append(q4_rec)
    return out


async def _fetch_default_sec_facts(
    ticker: str,
    *,
    fiscal_year_end_month: int | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Fetch public SEC EDGAR XBRL company facts via ``dalton_sec`` (Codex R2 #1 fix)."""
    if not is_mcp_server_enabled_by_capability("dalton_sec"):
        return [], "dalton_sec capability disabled"
    try:
        from plugins.dalton_sec import dalton_sec_mcp_server as sec_srv  # type: ignore[import-not-found]
    except Exception as exc:
        return [], f"dalton_sec unavailable: {exc}"
    try:
        status, effective_ticker, _market = await asyncio.to_thread(sec_srv._classify_sec_ticker, ticker)
        if status not in ("direct", "mapped") or not effective_ticker:
            return [], f"non-SEC issuer for {ticker} ({status})"
        cik10, _company_name = await asyncio.to_thread(sec_srv.resolve_cik, effective_ticker)
        payload = await asyncio.to_thread(sec_srv.fetch_company_facts, cik10)
        return _extract_facts_from_sec_companyfacts(
            payload,
            ticker=effective_ticker,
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


def _extract_pptx_text(raw_bytes: bytes) -> str:
    """Extract slide text (including tables) from a `.pptx` presentation using stdlib zipfile+ET."""
    slides_out: list[str] = []
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        slide_names = sorted(
            [n for n in zf.namelist() if re.match(r"^ppt/slides/slide\d+\.xml$", n)],
            key=lambda n: int(re.search(r"slide(\d+)\.xml$", n).group(1)),  # type: ignore[union-attr]
        )
        for idx, sname in enumerate(slide_names, start=1):
            xml_bytes = zf.read(sname)
            root = ET.fromstring(xml_bytes)
            lines: list[str] = [f"[Slide {idx}]"]
            # Preserve table rows with " | " separator and paragraphs on separate lines
            for elem in root.iter():
                tag = elem.tag.rsplit("}", 1)[-1]
                if tag == "tr":
                    row_cells: list[str] = []
                    for tc in elem:
                        if tc.tag.rsplit("}", 1)[-1] == "tc":
                            texts = [
                                t.text.strip()
                                for t in tc.iter()
                                if t.tag.rsplit("}", 1)[-1] == "t" and t.text and t.text.strip()
                            ]
                            if texts:
                                row_cells.append(" ".join(texts))
                    if row_cells:
                        lines.append(" | ".join(row_cells))
                elif tag == "txBody":
                    for p in elem:
                        if p.tag.rsplit("}", 1)[-1] == "p":
                            texts = [
                                t.text.strip()
                                for t in p.iter()
                                if t.tag.rsplit("}", 1)[-1] == "t" and t.text and t.text.strip()
                            ]
                            if texts:
                                lines.append(" ".join(texts))
            if len(lines) > 1:
                slides_out.append("\n".join(lines))
    return "\n\n".join(slides_out)


async def _discover_workspace_filing_paths(backend: Any) -> list[str]:
    """Auto-discover uploaded disclosure files (PDF/HTML/PPTX/JSON/MD/TXT/CSV)."""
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
            if low.endswith((".pdf", ".html", ".htm", ".pptx", ".ppt", ".json", ".md", ".txt", ".csv")):
                seen.add(rel)
                found.append(rel)
                if len(found) >= 16:
                    return found
    return found


async def _load_one_workspace_document(
    backend: Any,
    rel: str,
    *,
    fiscal_year_end_month: int | None = None,
) -> dict[str, Any]:
    """Load one workspace source file into a normalized SourceDocument dict."""
    low = rel.lower()
    doc_seg_basis = _detect_segment_basis(rel)
    base_doc: dict[str, Any] = {
        "id": rel,
        "source_type": "workspace_filing",
        "path": rel,
        "url": None,
        "title": Path(rel).name,
        "text": "",
        "facts": [],
        "segment_basis": doc_seg_basis,
        "opened": False,
        "error": None,
    }
    if low.endswith(".json"):
        txt = await _backend_read_text(backend, rel)
        if not txt:
            base_doc["error"] = f"文件不存在或无法读取：{rel}"
            return base_doc
        try:
            parsed = json.loads(txt)
        except Exception as exc:
            base_doc["error"] = f"JSON 解析失败：{exc}"
            return base_doc
        facts: list[dict[str, Any]] = []
        if isinstance(parsed, Mapping):
            title = str(parsed.get("title") or parsed.get("document") or Path(rel).name)
            base_doc["title"] = title
            doc_seg_basis = _detect_segment_basis(
                f"{rel} {title} {parsed.get('segment_basis') or ''}"
            ) or doc_seg_basis
            base_doc["segment_basis"] = doc_seg_basis
            if "facts" in parsed and isinstance(parsed.get("facts"), Mapping):
                facts.extend(
                    _extract_facts_from_sec_companyfacts(
                        parsed,
                        ticker=str(parsed.get("ticker") or ""),
                        fiscal_year_end_month=fiscal_year_end_month,
                    )
                )
            for list_key in ("facts", "items", "disclosures", "line_items"):
                arr = parsed.get(list_key)
                if isinstance(arr, list):
                    for item in arr:
                        if isinstance(item, Mapping):
                            norm_f = _normalize_structured_fact(
                                item,
                                default_source="workspace_filing",
                                default_citation=rel,
                                doc_segment_basis=doc_seg_basis,
                            )
                            if norm_f is not None:
                                facts.append(norm_f)
            if isinstance(parsed.get("text"), str) and parsed["text"].strip():
                base_doc["text"] = parsed["text"][:24000]
        elif isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, Mapping):
                    norm_f = _normalize_structured_fact(
                        item,
                        default_source="workspace_filing",
                        default_citation=rel,
                        doc_segment_basis=doc_seg_basis,
                    )
                    if norm_f is not None:
                        facts.append(norm_f)
        base_doc["facts"] = facts
        base_doc["opened"] = True
        return base_doc

    if low.endswith((".html", ".htm")):
        txt = await _backend_read_text(backend, rel)
        if not txt or not txt.strip():
            base_doc["error"] = f"HTML 文件不存在或为空：{rel}"
            return base_doc
        extracted = _extract_html_text(txt)
        base_doc["text"] = extracted[:24000]
        base_doc["segment_basis"] = doc_seg_basis or _detect_segment_basis(extracted[:800])
        base_doc["opened"] = True
        return base_doc

    if low.endswith((".md", ".txt", ".csv")):
        txt = await _backend_read_text(backend, rel)
        if not txt or not txt.strip():
            base_doc["error"] = f"文本文件不存在或为空：{rel}"
            return base_doc
        base_doc["text"] = txt[:24000]
        base_doc["segment_basis"] = doc_seg_basis or _detect_segment_basis(txt[:800])
        base_doc["opened"] = True
        return base_doc

    if low.endswith(".pptx"):
        raw_pptx = await _backend_read_bytes(backend, rel)
        if not raw_pptx:
            base_doc["error"] = f"演示文稿不存在或无法读取：{rel}"
            return base_doc
        try:
            extracted = _extract_pptx_text(raw_pptx)
        except Exception as exc:
            base_doc["error"] = f"PPTX 解析失败：{exc}"
            return base_doc
        base_doc["text"] = extracted[:24000]
        base_doc["segment_basis"] = doc_seg_basis or _detect_segment_basis(extracted[:800])
        base_doc["opened"] = bool(extracted.strip())
        if not base_doc["opened"]:
            base_doc["error"] = f"PPTX 未提取到可读文字：{rel}"
        return base_doc

    if low.endswith(".pdf"):
        raw_pdf = await _backend_read_bytes(backend, rel)
        if not raw_pdf:
            base_doc["error"] = f"PDF 文件不存在或无法读取：{rel}"
            return base_doc
        joined = ""
        try:
            import pypdf  # type: ignore[import-not-found]

            reader = pypdf.PdfReader(io.BytesIO(raw_pdf))
            pages = [p.extract_text() or "" for p in reader.pages[:25]]
            joined = "\n".join(pages).strip()
        except Exception:
            try:
                import fitz  # type: ignore[import-not-found]

                doc_pdf = fitz.open(stream=raw_pdf, filetype="pdf")
                try:
                    pages = [doc_pdf[i].get_text("text") or "" for i in range(min(25, len(doc_pdf)))]
                    joined = "\n".join(pages).strip()
                finally:
                    doc_pdf.close()
            except Exception:
                joined = ""
        if not joined:
            base_doc["error"] = f"PDF 无法提取文本：{rel}"
            return base_doc
        base_doc["text"] = joined[:24000]
        base_doc["segment_basis"] = doc_seg_basis or _detect_segment_basis(joined[:800])
        base_doc["opened"] = True
        return base_doc

    # Fallback: try reading as text
    txt = await _backend_read_text(backend, rel)
    if txt and txt.strip():
        base_doc["text"] = txt[:24000]
        base_doc["segment_basis"] = doc_seg_basis or _detect_segment_basis(txt[:800])
        base_doc["opened"] = True
        return base_doc
    base_doc["error"] = f"无法打开出处文件：{rel}"
    return base_doc


def _load_provenance_documents(
    provenance_records: Mapping[str, Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    docs: list[dict[str, Any]] = []
    for pid, rec in (provenance_records or {}).items():
        if not isinstance(rec, Mapping):
            continue
        body = rec.get("body_inline") or rec.get("result_snippet") or ""
        title = str(rec.get("title") or rec.get("identifier") or rec.get("source_type") or pid)
        url = str(rec.get("url") or "").strip() or None
        seg_basis = _detect_segment_basis(f"{title} {rec.get('segment_basis') or ''} {str(body)[:500]}")
        facts: list[dict[str, Any]] = []
        text = ""
        if isinstance(body, str) and body.strip():
            stripped = body.strip()
            text = stripped[:16000]
            if stripped.startswith("{") or stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                    if isinstance(parsed, Mapping):
                        for lk in ("facts", "items", "disclosures"):
                            arr = parsed.get(lk)
                            if isinstance(arr, list):
                                for item in arr:
                                    if isinstance(item, Mapping):
                                        nf = _normalize_structured_fact(
                                            item,
                                            default_source="provenance",
                                            default_citation=f"provenance:{pid} ({title})",
                                            doc_segment_basis=seg_basis,
                                        )
                                        if nf is not None:
                                            facts.append(nf)
                except Exception:
                    pass
        docs.append(
            {
                "id": f"provenance:{pid}",
                "source_type": "provenance",
                "path": None,
                "url": url,
                "title": title,
                "text": text,
                "facts": facts,
                "segment_basis": seg_basis,
                "opened": bool(text or facts),
                "error": None if (text or facts) else f"出处记录 {pid} 无正文内容",
            }
        )
    return docs


async def _default_url_fetcher(url: str) -> tuple[str | None, str | None]:
    """Fetch an uncached public web URL through the controlled ``src.tools.web.fetch`` service."""
    clean_url = str(url or "").strip()
    if not clean_url or not clean_url.lower().startswith(("http://", "https://")):
        return None, f"无效网页链接：{clean_url}"
    try:
        from src.tools.web.fetch import get_fetch_service
        from src.tools.web.types import FetchRequest

        svc = get_fetch_service()
        async with asyncio.timeout(20.0):
            resp = await svc.fetch(FetchRequest(urls=[clean_url], mode="full"))
        results = getattr(resp, "results", None) or []
        if not results:
            return None, f"网页抓取未返回结果：{clean_url}"
        first = results[0]
        body = getattr(first, "markdown", None) or getattr(first, "content", None) or ""
        if getattr(first, "ok", False) and isinstance(body, str) and body.strip():
            return body, None
        err_obj = getattr(first, "error", None)
        err_msg = getattr(err_obj, "message", None) or str(err_obj or "抓取失败")
        return None, f"网页抓取失败：{err_msg}"
    except Exception as exc:
        return None, f"网页抓取不可用({type(exc).__name__}: {exc})"


def _parse_research_host_facts_response(raw: Any, ticker: str) -> list[dict[str, Any]]:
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
    for lk in ("facts", "items", "disclosures", "filings", "rows", "data"):
        arr = body_obj.get(lk)
        if isinstance(arr, list):
            for item in arr:
                if isinstance(item, Mapping):
                    item_cit = str(
                        item.get("citation")
                        or item.get("url")
                        or item.get("filing_url")
                        or item.get("doc_id")
                        or item.get("id")
                        or f"研究宿主披露源 ({ticker})"
                    )
                    nf = _normalize_structured_fact(
                        item,
                        default_source="research_host",
                        default_citation=item_cit,
                    )
                    if nf is not None:
                        if item.get("url") or item.get("filing_url"):
                            nf["url"] = str(item.get("url") or item.get("filing_url")).strip()
                        if item.get("doc_id") or item.get("id"):
                            nf["doc_id"] = str(item.get("doc_id") or item.get("id")).strip()
                        if item.get("path"):
                            nf["path"] = _norm_rel(str(item.get("path")))
                        out_facts.append(nf)
    return out_facts


async def _fetch_default_research_host_facts(ticker: str) -> tuple[list[dict[str, Any]], str | None]:
    """Fetch disclosures with cutover-state-aware routing.

    - In pre-cutover / rollback ``b3b_steady``: keeps the baseline ``e47e1f770`` bridge path
      for both CN/HK filings and non-CN/HK SEC financials (removed after Batch 4 cutover completes).
    - In Batch 4 (``b4_forwarding`` / ``b4_discord_only``):
      - ``CN_HK`` tickers call ``dalton-research-host`` ``/mcp/cnhk`` native ``filings`` tool.
      - Non-CN/HK tickers use ``_fetch_default_sec_facts()`` (public ``dalton_sec`` EDGAR connector).
    - In ``cutover_mode_conflict``: fails closed.
    """
    if not (
        has_capability(CapabilityId.RESEARCHDATA_BRIDGE) or has_capability(CapabilityId.CN_HK)
    ):
        return [], "research_host capability disabled"

    from src.dalton.capabilities import ConnectorCutoverState, resolve_connector_cutover_state

    cutover_state = resolve_connector_cutover_state()
    if cutover_state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT:
        return [], "研究宿主连接器处于切换冲突态(cutover_mode_conflict)"
    if cutover_state is ConnectorCutoverState.CORE_SPLIT_PUBLIC:
        return [], "research_host capability disabled"

    def _is_cn_hk_ticker(tk: str) -> bool:
        t = tk.strip().upper()
        return bool(
            re.fullmatch(r"\d{4,6}(?:\.(?:HK|SH|SZ|SS|BJ))?", t)
            or t.endswith((".HK", ".SH", ".SZ", ".SS", ".BJ"))
        )

    use_cn_hk = has_capability(CapabilityId.CN_HK) and _is_cn_hk_ticker(ticker)
    use_b4_connector = cutover_state in (
        ConnectorCutoverState.B4_FORWARDING,
        ConnectorCutoverState.B4_DISCORD_ONLY,
    )

    if use_b4_connector:
        if not use_cn_hk:
            return await _fetch_default_sec_facts(ticker)
        try:
            from src.dalton.settings import (
                get_dalton_research_host_base_url,
                get_dalton_research_host_token,
            )

            base_url = get_dalton_research_host_base_url().strip()
            token = get_dalton_research_host_token().strip()
            endpoint = f"{base_url.rstrip('/')}/mcp/cnhk" if base_url else ""
        except Exception as exc:
            logger.warning(
                "[model_audit] Failed to resolve research-host connector endpoint",
                exc_info=True,
            )
            return [], f"研究宿主连接器地址解析失败({type(exc).__name__}: {exc})"
        if not endpoint:
            return [], "研究宿主连接器未配置"

        from src.dalton.autonomy.probes.cnhk import build_cnhk_filings_request

        def _call_cnhk_connector_sync() -> list[dict[str, Any]]:
            import urllib.request

            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            start_iso = f"{datetime.now(timezone.utc).year - 2}-01-01"
            tool_name, tool_args = build_cnhk_filings_request(
                ticker,
                start_iso,
                now_iso,
                limit=10,
                use_connector=True,
            )
            payload = {
                "jsonrpc": "2.0",
                "id": f"model-audit-facts-{ticker}",
                "method": "tools/call",
                "params": {
                    "name": tool_name,
                    "arguments": tool_args,
                },
            }
            headers = {"Content-Type": "application/json", "Accept": "application/json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            req = urllib.request.Request(
                endpoint,
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                raw = json.loads(resp.read().decode("utf-8", errors="replace"))
            return _parse_research_host_facts_response(raw, ticker)

        try:
            facts = await asyncio.to_thread(_call_cnhk_connector_sync)
            if not facts:
                return [], "研究宿主连接器未返回可比财务事实"
            return facts, None
        except Exception as exc:
            return [], f"研究宿主连接器不可用({type(exc).__name__})"

    # b3b_steady (切换前 / 回滚落点)：保留主分支 e47e1f770 原有桥路由路径，第 4 批切换完成后删除
    try:
        from src.dalton.data_map import resolve_researchdata_endpoint_and_token

        url, token, _handoff = resolve_researchdata_endpoint_and_token()
    except Exception as exc:
        logger.warning(
            "[model_audit] Failed to resolve researchdata endpoint",
            exc_info=True,
        )
        return [], f"研究宿主连接器地址解析失败({type(exc).__name__}: {exc})"
    if not url:
        return [], "研究宿主连接器未配置"

    def _call_bridge_sync() -> list[dict[str, Any]]:
        import urllib.request

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        start_iso = f"{datetime.now(timezone.utc).year - 2}-01-01"
        if use_cn_hk:
            arguments: dict[str, Any] = {  # b3b_steady-compat
                "route": "cn-hk",
                "operation": "filings",
                "ticker": ticker,
                "start": start_iso,
                "end": now_iso,
                "limit": 10,
            }
        else:
            arguments = {  # b3b_steady-compat
                "route": "sec",
                "operation": "financials",
                "ticker": ticker,
            }

        payload = {
            "jsonrpc": "2.0",
            "id": f"model-audit-facts-{ticker}",
            "method": "tools/call",
            "params": {
                "name": "finance",
                "arguments": arguments,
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
        return _parse_research_host_facts_response(raw, ticker)

    try:
        facts = await asyncio.to_thread(_call_bridge_sync)
        if not facts:
            return [], "研究宿主连接器未返回可比财务事实"
        return facts, None
    except Exception as exc:
        return [], f"研究宿主连接器不可用({type(exc).__name__})"


def _match_source_documents_for_cell(
    cell: Mapping[str, Any],
    docs: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Strictly match a cell's citation against loaded SourceDocuments.

    Matches ONLY the exact cited source itself:
    - exact normalized relative path (never basename-only),
    - exact normalized full URL (never URL substring), or
    - explicit document ID / exact full title named in the citation note
      (never fuzzy keyword overlap or document category / source_kind matching).

    Returns ``(matched_opened_docs, matched_unopenable_docs)``.
    """
    cite = cell.get("citation") or {}
    ref_paths = [_norm_rel(p).lower() for p in (cite.get("referenced_paths") or []) if _norm_rel(p)]
    ref_urls = [_norm_url(u) for u in (cite.get("referenced_urls") or []) if _norm_url(u)]
    stripped = str(cite.get("stripped_note") or "").strip()
    low_note = stripped.lower()

    opened: list[dict[str, Any]] = []
    unopenable: list[dict[str, Any]] = []

    def _add(doc: dict[str, Any]) -> None:
        bucket = opened if doc.get("opened") else unopenable
        if doc not in bucket:
            bucket.append(doc)

    # 1. Strict exact path match (never basename match)
    if ref_paths:
        for rp in ref_paths:
            for doc in docs:
                dp = _norm_rel(str(doc.get("path") or "")).lower()
                if dp and dp == rp:
                    _add(doc)

    # 2. Strict exact normalized URL match (never URL substring match)
    if ref_urls:
        for ru in ref_urls:
            for doc in docs:
                du = _norm_url(str(doc.get("url") or ""))
                if du and du == ru:
                    _add(doc)

    # 3. Strict explicit document ID match (e.g. provenance record ID / exact doc ID)
    # Only when no explicit path/URL was cited, or to bind explicit provenance IDs alongside them.
    if low_note and not (opened or unopenable) and not ref_paths and not ref_urls:
        note_norm_ws = re.sub(r"\s+", " ", low_note).strip()
        for doc in docs:
            doc_id = str(doc.get("id") or "").strip().lower()
            if doc_id and len(doc_id) >= 4:
                # Require exact equality or standalone token boundary match on the full document ID
                if note_norm_ws == doc_id or re.search(
                    rf"(?:^|[\s,;，；()（）\[\]【】<>《》]){re.escape(doc_id)}(?:$|[\s,;，；()（）\[\]【】<>《》])",
                    note_norm_ws,
                ):
                    _add(doc)
                    continue
            # Exact full title match (non-generic, >= 6 chars) when provenance has no URL/path
            doc_title = re.sub(r"\s+", " ", str(doc.get("title") or "").strip().lower())
            if (
                doc_title
                and len(doc_title) >= 6
                and not doc.get("path")
                and not doc.get("url")
                and note_norm_ws == doc_title
            ):
                _add(doc)

    return opened, unopenable


_SUB_ANNUAL_PERIOD_RE = re.compile(
    r"(?:^|[^0-9a-z])(?:"
    r"[1-4]q\s*\d{2,4}|q[1-4](?:\s*(?:fy)?\d{2,4})?|\d{2,4}\s*q[1-4]"
    r"|(?:first|second|third|fourth|1st|2nd|3rd|4th)[\s\-]+quarter|quarters?|(?:average\s+)?quarterly(?=\s+(?!basis|reporting|reports?|filings?|results?\s+announcements?)[a-z])"
    r"|(?:three|six|nine)\s+and\s+(?:six|nine|twelve)\s+months?"
    r"|three\s+months?\s+ended|six\s+months?\s+ended|nine\s+months?\s+ended"
    r"|h[12](?:\s*(?:fy)?\d{2,4})?|[12]h(?:\s*(?:fy)?\d{2,4})?"
    r"|(?:6m|9m|ytd)(?:\s*(?:fy)?\d{2,4})?"
    r"|(?:first|second)[\s\-]+half|half[\s\-]year"
    r")(?:$|[^0-9a-z])"
    r"|(?:第?[一二三四1-4]\s*季度|单季|一季度|二季度|三季度|四季度|季报"
    r"|上半年|下半年|半年度?|前\s*[三六九369]\s*个月|累计|年初至今)",
    re.IGNORECASE,
)
# "全年累计" is full-year wording ("2025年全年累计实现营业收入…"); any other "累计" / "年初至今"
# still marks a partial-year figure.
_FULL_YEAR_CUMULATIVE_RE = re.compile(r"全年\s*累计")


def _period_matches_text(period_norm: str, period_raw: str, text: str) -> bool:
    """Return True if ``text`` explicitly mentions the same period as ``(period_norm, period_raw)``.

    For annual ``FY<YYYY>`` periods, bare years (e.g. ``2025`` or ``2025年``) are NEVER treated as
    confirmed full-year disclosures, and any line mentioning a quarter/half/cumulative period returns False.
    """
    low = text.lower()
    m_fy = re.match(r"^FY(\d{4})$", period_norm, re.IGNORECASE)
    if m_fy:
        yyyy = m_fy.group(1)
        yy = yyyy[-2:]
        explicit_fy = re.search(
            rf"(?:^|[^0-9a-z])(?:"
            rf"fy\s*{yyyy}|fy\s*{yy}"
            rf"|full[\s\-]*year\s*(?:fy\s*)?(?:{yyyy}|{yy})"
            rf"|(?:{yyyy}|{yy})\s*full[\s\-]*year"
            # "year ended December 31, 2025" / "Dec. 31, 2025" / "31 December 2025" / "ended in 2025"
            rf"|(?:fiscal\s+years?|years?|twelve\s+months?|12\s+months?)\s+"
            rf"(?:ended\s+(?:[a-z]+\.?\s+\d{{1,2}},?\s*|\d{{1,2}}\s+[a-z]+\.?,?\s*|[^.,;:\n]{{0,32}}))?{yyyy}"
            rf"|{yyyy}\s*(?:财年|财政年度|年度|年\s*全年|全年)"
            rf"|全年\s*{yyyy}"
            rf"|截至\s*{yyyy}\s*年\s*\d{{1,2}}\s*月\s*\d{{1,2}}\s*日\s*止?\s*(?:年度|财年|财政年度|全年|十二个月)"
            rf")(?:$|[^0-9a-z])",
            low,
        )
        # A line mentioning a quarter / half-year / year-to-date period is never unambiguous FY.
        check = _FULL_YEAR_CUMULATIVE_RE.sub("全年", low)
        # "截至2025年12月31日止年度，累计…" — "累计" qualified by the full-year period is still
        # full year, as long as the line has no other cut-off date and no "年初至今".
        if (
            explicit_fy
            and "止年度" in check
            and "年初至今" not in check
            and len(re.findall(r"截[至止]", check)) == 1
            # only one full date on the line, and no month range such as "1-9月"
            and len(re.findall(r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", check)) == 1
            and not re.search(r"\d{1,2}\s*[-–—至]\s*\d{1,2}\s*月", check)
        ):
            check = check.replace("累计", " ")
        if _SUB_ANNUAL_PERIOD_RE.search(check):
            return False
        return bool(explicit_fy)

    if period_norm and period_norm.lower() in low:
        return True
    if period_raw and period_raw.lower() in low:
        return True
    # Match common variants: 3Q26 <-> Q3 2026 / 3Q 2026 / Q326 / 2026Q3
    m_q = re.match(r"^([1-4])Q(\d{2})$", period_norm, re.IGNORECASE)
    if m_q:
        q = m_q.group(1)
        yy = m_q.group(2)
        yyyy = f"20{yy}"
        pat = rf"(?:(?:^|[^0-9a-z])(?:{q}q\s*{yy}|{q}q\s*{yyyy}|q{q}\s*(?:fy)?{yy}|q{q}\s*(?:fy)?{yyyy}|(?:fy)?{yyyy}\s*q{q}|(?:fy)?{yy}\s*q{q})(?:$|[^0-9a-z]))"
        if re.search(pat, low):
            return True
    m_cum = re.match(r"^(6M|9M|2H|YTD)(\d{4})$", period_norm, re.IGNORECASE)
    if m_cum:
        tag = m_cum.group(1).upper()
        yyyy = m_cum.group(2)
        yy = yyyy[-2:]
        alts = ["h1", "1h", "6m"] if tag == "6M" else ([tag.lower()])
        for a in alts:
            if re.search(rf"(?:^|[^0-9a-z])(?:{a}\s*{yyyy}|{a}\s*{yy}|{yyyy}\s*{a}|{yy}\s*{a})(?:$|[^0-9a-z])", low):
                return True
    return False


_QUOTE_FORM_STRIP_RE = re.compile(r"\b(?:10-[KQ]|20-F|40-F|6-K|8-K)(?:/A)?\b", re.IGNORECASE)
# Whole month names or their standard abbreviations only ("mar" must not match "market").
_MONTH_NAME_RE = (
    r"(?:january|february|march|april|may|june|july|august|september|october|november|december"
    r"|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\b\.?"
)
# Dates and SEC accession numbers carry digits that are not financial values.
_QUOTE_DATE_STRIP_RE = re.compile(
    r"(?<!\d)\d{10}-\d{2}-\d{6}(?!\d)"
    rf"|\b{_MONTH_NAME_RE}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,\s*|\s+)(?:19|20)\d{{2}}(?!\d)"
    rf"|(?<!\d)\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH_NAME_RE},?\s+(?:19|20)\d{{2}}(?!\d)"
    r"|(?<!\d)(?:19|20)\d{2}[-/.]\d{1,2}[-/.]\d{1,2}(?!\d)|(?<!\d)\d{1,2}/\d{1,2}/(?:19|20)?\d{2}(?!\d)"
    r"|\d{4}\s*年\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?",
    re.IGNORECASE,
)
_QUOTE_NUMBER_RE = re.compile(
    r"[\(（]\s*(?:\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)\s*[\)）]"
    r"|(?<![A-Za-z0-9.])[-−]?(?:\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?=(?:$|[^A-Za-z0-9.]|(?:k|m|b|t|mn|bn|mm)(?![A-Za-z0-9])))",
    re.IGNORECASE,
)
# Loss wording that makes an unsigned figure negative. Single characters such as "负" or "亏" are not
# enough on their own ("负债", "负责"); "负" counts only when it sits directly before the number.
_LOSS_WORD_RE = re.compile(r"(?:\blosse?s?\b|\bdeficits?\b|\bnegative\b|亏损|净亏)", re.IGNORECASE)


def _quote_contains_value(quote: str | None, target_value: float) -> bool:
    """Return True iff ``quote`` contains a numeric token matching ``target_value``."""
    q = str(quote or "").strip()
    if not q:
        return False
    cleaned = _QUOTE_DATE_STRIP_RE.sub(" ", _QUOTE_FORM_STRIP_RE.sub(" ", q))
    tol = max(1e-6, 1e-6 * abs(float(target_value)))
    nums: list[float] = []
    neg_prefixed: list[float] = []
    for m in _QUOTE_NUMBER_RE.finditer(cleaned):
        v = _parse_signed_number_token(m.group(0))
        if v is None:
            continue
        if cleaned[max(0, m.start() - 1) : m.start()] == "负":
            neg_prefixed.append(-abs(v))
        else:
            nums.append(v)
    if any(abs(n - target_value) <= tol for n in nums + neg_prefixed):
        return True
    if target_value < 0 and _LOSS_WORD_RE.search(cleaned):
        if any(abs(n - abs(target_value)) <= tol for n in nums):
            return True
    return False


def _window_quote_around_value(text: str, target_value: float, max_chars: int = 280) -> str:
    """Ensure a bounded excerpt (<= ``max_chars``) preserves ``target_value`` when present in ``text``."""
    s = str(text or "").strip()
    if len(s) <= max_chars:
        return s
    head = s[:max_chars]
    if _quote_contains_value(head, target_value):
        return head
    tol = max(1e-6, 1e-6 * abs(float(target_value)))
    for m in _QUOTE_NUMBER_RE.finditer(s):
        v = _parse_signed_number_token(m.group(0))
        if v is None:
            continue
        if abs(v - target_value) <= tol or (target_value < 0 and abs(v - abs(target_value)) <= tol):
            half = max_chars // 2
            start = max(0, m.start() - half)
            end = min(len(s), start + max_chars)
            start = max(0, end - max_chars)
            snippet = s[start:end].strip()
            if _quote_contains_value(snippet, target_value):
                return snippet
    return head


def _parse_signed_number_token(raw_tok: str) -> float | None:
    """Parse a number token, treating accounting parentheses ``(120)`` / ``（120）`` as negative."""
    s = str(raw_tok or "").strip()
    if not s:
        return None
    is_neg = False
    if (s.startswith("(") and s.endswith(")")) or (s.startswith("（") and s.endswith("）")):
        is_neg = True
        s = s[1:-1].strip()
    s = s.replace(",", "").replace("−", "-")
    try:
        val = float(s)
    except ValueError:
        return None
    return -abs(val) if is_neg else val


def _extract_signed_numbers(text: str) -> list[float]:
    """Extract all signed numbers from ``text`` (parenthesized numbers read as negative)."""
    out: list[float] = []
    for m in _NUMBER_TOKEN_RE.finditer(text):
        v = _parse_signed_number_token(m.group(0))
        if v is not None:
            # "负120" (directly prefixed) is a negative figure
            if text[max(0, m.start() - 1) : m.start()] == "负":
                v = -abs(v)
            out.append(v)
    return out


def _split_pipe_cells(line: str) -> list[str]:
    """Split a ``|``-delimited table row while preserving empty interior cells."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


_MD_TABLE_SEP_RE = re.compile(r"^[\s|:\-—–]+$")


def _is_table_separator_line(line: str) -> bool:
    s = line.strip()
    return bool(s) and "|" in s and bool(_MD_TABLE_SEP_RE.match(s))


def _metric_matches_line(cell: Mapping[str, Any], line: str, *, is_label_cell: bool = False) -> bool:
    """Return True if ``line`` (or a table row's label column) unambiguously refers to ``cell``'s metric."""
    low_line = re.sub(r"\s+", " ", line.strip().lower())
    if not low_line:
        return False
    label = str(cell.get("label") or "").strip().lower()
    stripped_lbl = re.sub(r"\s*[\(（][^)）]*[\)）]\s*$", "", label).strip()
    is_seg = bool(cell.get("in_segment_section") or cell.get("segment_basis"))

    if is_label_cell:
        stripped_row = re.sub(r"\s*[\(（][^)）]*[\)）]\s*$", "", low_line).strip()
        if stripped_lbl and stripped_row == stripped_lbl:
            return True
        if is_seg:
            # Segment rows preserve segment identity and never generalize to consolidated aliases
            return bool(stripped_lbl and len(stripped_lbl) >= 2 and stripped_row == stripped_lbl)
        row_mkey = _normalize_metric_key(low_line, is_segment=False)
        return bool(row_mkey and row_mkey == str(cell.get("metric_key") or ""))

    if stripped_lbl and len(stripped_lbl) >= 2 and stripped_lbl in low_line:
        return True
    if is_seg:
        return False
    mkey = str(cell.get("metric_key") or "")
    for key, aliases in _METRIC_ALIASES:
        if key == mkey:
            for alias in aliases:
                if alias in _SUBSTRING_SAFE_ALIASES and alias in low_line:
                    return True
            break
    return False


def _extract_facts_from_source_text(
    doc: Mapping[str, Any],
    cell: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Deterministically extract candidate facts for ``cell`` from an opened SourceDocument's text.

    Binds metric row, period column, unit, currency, basis, and sign (parentheses -> negative)
    strictly within the same table or same prose line/block. Preserves empty table columns and
    returns no fact (yielding ``MISSING_EVIDENCE``) whenever row/column/period/segment binding
    is ambiguous.
    """
    text = str(doc.get("text") or "")
    if not text.strip():
        return []

    raw_lines = text.splitlines()
    non_empty_lines = [ln.strip() for ln in raw_lines if ln.strip()]
    top_header = "\n".join(non_empty_lines[:6])
    doc_currency = _normalize_currency(top_header)
    doc_scale, doc_scale_exp = _parse_unit_scale(top_header)
    doc_basis = _normalize_accounting_basis(top_header, default="unknown")
    doc_seg_basis = doc.get("segment_basis") or _detect_segment_basis(top_header)

    found: list[dict[str, Any]] = []
    per_share = bool(cell.get("per_share"))
    non_monetary = bool(cell.get("non_monetary"))
    cell_period = str(cell["period"])
    cell_period_raw = str(cell["period_raw"])
    cell_seg_basis = cell.get("segment_basis")

    # Per-table & per-block state (reset whenever leaving a table or hitting a new section heading)
    active_table_header_row: str | None = None
    active_table_header_parts: list[str] | None = None
    active_table_period_cols: list[tuple[int, str, str | None]] | None = None  # [(col_idx, norm_p, col_seg_basis)]
    block_currency = doc_currency
    block_scale = doc_scale
    block_scale_exp = doc_scale_exp
    block_basis = doc_basis
    block_seg_basis = doc_seg_basis

    def _strip_period_tokens(s: str) -> str:
        c = re.sub(
            r"[\(（][^\)）]*(?:[1-4]Q\d{2,4}|Q[1-4]\s*\d{2,4}|FY\d{2,4}|20\d{2})[^\)）]*[\)）]",
            " ",
            s,
            flags=re.IGNORECASE,
        )
        c = _QUOTE_DATE_STRIP_RE.sub(" ", c)
        c = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", " ", c)
        c = re.sub(r"(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", " ", c)
        c = re.sub(
            r"\b(?:[1-4]Q\d{2,4}|Q[1-4]\s*(?:FY)?\d{2,4}|FY\d{2,4}|(?:6M|9M|H1|1H|H2|2H)\s*\d{2,4})\b",
            " ",
            c,
            flags=re.IGNORECASE,
        )
        return c

    def _emit_fact(
        *,
        num_val: float,
        value_segment: str,
        ln: str,
        quote_text: str,
        col_seg_basis: str | None,
    ) -> None:
        line_scale, line_scale_exp = _parse_unit_scale(f"{value_segment} {ln}")
        if per_share:
            eff_scale: float | None = 1.0
            eff_scale_exp = True
        elif line_scale_exp:
            eff_scale, eff_scale_exp = line_scale, True
        elif block_scale_exp:
            eff_scale, eff_scale_exp = block_scale, True
        elif non_monetary:
            eff_scale, eff_scale_exp = 1.0, True
        else:
            eff_scale, eff_scale_exp = None, False

        eff_curr = _normalize_currency(f"{value_segment} {ln}") or block_currency
        eff_basis = _normalize_accounting_basis(ln, default=block_basis)
        # Prefer explicit column basis > row basis > block/table basis
        eff_seg_basis = col_seg_basis or _detect_segment_basis(ln) or block_seg_basis
        eps_t = _detect_eps_type(str(cell["metric_key"]), ln) if per_share else None
        sb = _detect_share_basis(ln, top_header) if per_share else None

        found.append(
            {
                "metric_key": cell["metric_key"],
                "label": cell["label"],
                "period": cell_period,
                "period_kind": cell["period_kind"],
                "fy": cell["fy"],
                "quarter": cell["quarter"],
                "value": num_val,
                "unit_scale": eff_scale,
                "unit_scale_explicit": eff_scale_exp,
                "unit_text": value_segment,
                "currency": eff_curr,
                "accounting_basis": eff_basis,
                "segment_basis": eff_seg_basis,
                "scope": None,
                "taxonomy": None,
                "concept": None,
                "eps_type": eps_t,
                "share_basis": sb,
                "start": None,
                "end": None,
                "source": doc.get("source_type") or "cited_source",
                "citation": f"{doc.get('id') or doc.get('title')}",
                "quote": _window_quote_around_value(quote_text, num_val, max_chars=280),
            }
        )

    for raw_ln in raw_lines:
        ln = raw_ln.strip()
        if not ln:
            # Blank line ends any active pipe table so column indices never bleed into a later table
            active_table_header_row = None
            active_table_header_parts = None
            active_table_period_cols = None
            continue

        if "|" not in ln:
            # Non-table line ends active table and updates current block/section metadata
            active_table_header_row = None
            active_table_header_parts = None
            active_table_period_cols = None
            hc = _normalize_currency(ln)
            if hc:
                block_currency = hc
            hs, hs_exp = _parse_unit_scale(ln)
            if hs_exp:
                block_scale, block_scale_exp = hs, True
            hb = _normalize_accounting_basis(ln, default="unknown")
            if hb != "unknown":
                block_basis = hb
            hsb = _detect_segment_basis(ln)
            if hsb is not None:
                block_seg_basis = hsb

            # Prose line: ONLY extract when the SAME line explicitly contains BOTH metric and period
            # AND a single unambiguous signed number after stripping period/date tokens.
            if _metric_matches_line(cell, ln, is_label_cell=False) and _period_matches_text(
                cell_period, cell_period_raw, ln
            ):
                val_clean = _strip_period_tokens(ln)
                val_clean = re.sub(
                    r"(?:^|(?<![0-9a-zA-Z]))(?:19|20)\d{2}(?:\s*(?:财年|财政年度|年度|年\s*全年|全年|年))?(?![0-9a-zA-Z])",
                    " ",
                    val_clean,
                )
                nums = _extract_signed_numbers(val_clean)
                if len(nums) == 1:
                    _emit_fact(
                        num_val=nums[0],
                        value_segment=ln,
                        ln=ln,
                        quote_text=ln,
                        col_seg_basis=None,
                    )
            continue

        # Inside a pipe-delimited table
        if _is_table_separator_line(ln):
            continue

        parts = _split_pipe_cells(ln)
        if len(parts) < 2:
            continue

        # Check if this row is a period column header row for the current table
        parsed_parts = [_normalize_period(p) for p in parts]
        period_hits = [
            (idx, norm_p, _detect_segment_basis(parts[idx]))
            for idx, (norm_p, p_kind, _, _) in enumerate(parsed_parts)
            if idx >= 1 and p_kind != "other"
        ]
        non_period_numeric = any(
            parsed_parts[i][1] == "other" and bool(_NUMBER_TOKEN_RE.search(parts[i]))
            for i in range(1, len(parts))
        )
        if period_hits and not non_period_numeric:
            # New table header row: replace previous table's period column map completely!
            active_table_header_row = ln
            active_table_header_parts = parts
            active_table_period_cols = period_hits
            # Update table-local metadata from header row if declared
            th_c = _normalize_currency(ln)
            if th_c:
                block_currency = th_c
            th_s, th_s_exp = _parse_unit_scale(ln)
            if th_s_exp:
                block_scale, block_scale_exp = th_s, True
            th_b = _normalize_accounting_basis(ln, default="unknown")
            if th_b != "unknown":
                block_basis = th_b
            continue

        # Data row inside a pipe table
        row_label = parts[0]
        if not _metric_matches_line(cell, row_label, is_label_cell=True):
            continue

        if active_table_period_cols is not None:
            # Table has an explicit period header row: locate the EXACT period column in THIS table!
            matching_cols = [
                (c_idx, col_sb)
                for (c_idx, norm_p, col_sb) in active_table_period_cols
                if norm_p == cell_period
            ]
            if not matching_cols:
                # This table does NOT contain the cell's period -> skip (never borrow another table's column!)
                continue
            if len(matching_cols) > 1:
                # Multiple columns for the same period (e.g. old vs restated segment basis):
                # disambiguate strictly by matching segment_basis; if still ambiguous, skip!
                if cell_seg_basis:
                    matching_cols = [(ci, csb) for (ci, csb) in matching_cols if csb == cell_seg_basis]
                if len(matching_cols) != 1:
                    continue
            target_idx, target_col_sb = matching_cols[0]
            if target_idx >= len(parts):
                continue
            val_seg = parts[target_idx]
            val_clean = _strip_period_tokens(val_seg)
            nums = _extract_signed_numbers(val_clean)
            if len(nums) != 1:
                continue
            full_q = f"{active_table_header_row} || {ln}" if active_table_header_row else ln
            if len(full_q) <= 280 and _quote_contains_value(full_q, nums[0]):
                quote_s = full_q
            else:
                hdr_label = active_table_header_parts[0] if active_table_header_parts else ""
                target_hdr = (
                    active_table_header_parts[target_idx]
                    if (active_table_header_parts and target_idx < len(active_table_header_parts))
                    else cell_period
                )
                unit_ctx = f" ({hdr_label})" if (hdr_label and hdr_label.lower() != row_label.lower()) else ""
                quote_s = f"{row_label}{unit_ctx} | {target_hdr} | {val_seg}"
            _emit_fact(
                num_val=nums[0],
                value_segment=val_seg,
                ln=ln,
                quote_text=quote_s,
                col_seg_basis=target_col_sb,
            )
        else:
            # Headerless key-value row (e.g. `Total Revenue | 3Q26 | 人民币 12.5 亿元` from HTML/PPTX):
            # require an explicit period cell matching cell_period AND an unambiguous adjacent value cell.
            matching_p_indices = [
                i
                for i in range(1, len(parts))
                if parsed_parts[i][1] != "other" and parsed_parts[i][0] == cell_period
            ]
            if len(matching_p_indices) != 1:
                continue
            p_idx = matching_p_indices[0]
            p_col_sb = _detect_segment_basis(parts[p_idx])
            if p_idx + 1 >= len(parts):
                continue
            # Ensure no second unrelated period column follows in the same row
            other_periods = [
                i for i in range(1, len(parts)) if i != p_idx and parsed_parts[i][1] != "other"
            ]
            if other_periods:
                continue
            val_seg = parts[p_idx + 1]
            val_clean = _strip_period_tokens(val_seg)
            nums = _extract_signed_numbers(val_clean)
            if len(nums) != 1:
                continue
            _emit_fact(
                num_val=nums[0],
                value_segment=val_seg,
                ln=ln,
                quote_text=ln,
                col_seg_basis=p_col_sb,
            )

    return found


def _check_fact_comparability(
    cell: Mapping[str, Any],
    fact: Mapping[str, Any],
) -> tuple[bool, str | None]:
    """Check whether ``fact`` is strictly comparable to ``cell``.

    Returns ``(is_comparable, mismatch_reason)``.
    Never guesses currency, unit scale, accounting basis, or segment basis.
    """
    # 1. Segment basis check (old vs new/restated):
    #    For segment rows (or when either side declares a segment basis), BOTH sides MUST be known and equal.
    cell_sb = cell.get("segment_basis")
    fact_sb = fact.get("segment_basis")
    is_seg_context = bool(cell.get("in_segment_section") or cell_sb or fact_sb)
    if is_seg_context:
        if not cell_sb or not fact_sb:
            return False, (
                f"分部口径未同时明确（模型={cell_sb or '未知'}，出处={fact_sb or '未知'}），记为缺证据"
            )
        if cell_sb != fact_sb:
            c_zh = "新口径（重述）" if cell_sb == "new_restated" else "旧口径（原披露）"
            f_zh = "新口径（重述）" if fact_sb == "new_restated" else "旧口径（原披露）"
            return False, f"口径不同：模型为{c_zh}，出处为{f_zh}"

    # 2. Unit scale check
    if not cell.get("unit_scale_explicit") or cell.get("unit_scale") is None:
        return False, "模型表头未明确单位/量纲，无法确认换算比例"
    if not fact.get("unit_scale_explicit") or fact.get("unit_scale") is None:
        return False, "出处原文未明确单位/量纲，无法确认换算比例"

    # 3. Currency check (for monetary metrics)
    if not cell.get("non_monetary"):
        model_curr = cell.get("currency")
        fact_curr = fact.get("currency")
        if not model_curr or not fact_curr:
            return False, f"币种未明确（模型={model_curr or '未知'}，出处={fact_curr or '未知'}）"
        if model_curr != fact_curr:
            return False, f"币种不同（模型={model_curr}，出处={fact_curr}）"

    # 4. Accounting basis check (never default unknown to statutory!)
    # Operational non-monetary metrics (MAU, subscribers, orders, etc.) do not carry GAAP/IFRS basis.
    if not cell.get("non_monetary"):
        mkey = str(cell.get("metric_key") or "")
        mb = str(cell.get("accounting_basis") or "unknown").lower()
        fb = str(fact.get("accounting_basis") or "unknown").lower()
        basis_sensitive = mkey in _BASIS_SENSITIVE_METRICS or bool(cell.get("per_share"))
        if mb == "non_gaap" and fb != "non_gaap":
            return False, f"会计口径不同（模型={mb}，出处={fb}）"
        if fb == "non_gaap" and mb != "non_gaap":
            return False, f"会计口径不同（模型={mb}，出处={fb}）"
        if mb in ("gaap", "ifrs") and fb in ("gaap", "ifrs") and mb != fb:
            return False, f"会计准则不同（模型={mb}，出处={fb}）"
        if basis_sensitive and (mb == "unknown" or fb == "unknown"):
            return False, f"利润/EPS 行项会计口径未同时明确（模型={mb}，出处={fb}），无法确认可比性"

    # 5. Per-share EPS dimensions
    if cell.get("per_share"):
        m_eps = cell.get("eps_type")
        f_eps = fact.get("eps_type")
        if not m_eps or not f_eps or m_eps != f_eps:
            return False, f"EPS 稀释口径未确认或不同（模型={m_eps or '未知'}，出处={f_eps or '未知'}）"
        m_sb = cell.get("share_basis")
        f_sb = fact.get("share_basis")
        if not m_sb or not f_sb or m_sb != f_sb:
            return False, f"每股/每 ADS 口径未确认或不同（模型={m_sb or '未知'}，出处={f_sb or '未知'}）"

    return True, None


def _select_unambiguous_fact(
    comparable: Sequence[dict[str, Any]],
    *,
    model_scale: float,
    per_share: bool,
) -> tuple[dict[str, Any] | None, str | None]:
    """Select an unambiguous fact from ``comparable`` WITHOUT guessing by ``filed`` date.

    If multiple comparable facts disagree beyond tolerance or carry conflicting scopes/bases,
    returns ``(None, ambiguity_reason)`` -> ``MISSING_EVIDENCE``.
    """
    if not comparable:
        return None, None

    bases = {str(f.get("accounting_basis") or "unknown") for f in comparable} - {"unknown", "statutory"}
    if len(bases) > 1:
        return None, f"出处存在多个不同会计口径（{', '.join(sorted(bases))}），无法确认唯一可比值"

    scopes = {str(f.get("scope") or "") for f in comparable if f.get("scope")}
    if len(scopes) > 1:
        return None, f"出处存在多个不同业务/合并口径（{', '.join(sorted(scopes))}），无法确认唯一可比值"

    seg_bases = {str(f.get("segment_basis") or "") for f in comparable if f.get("segment_basis")}
    if len(seg_bases) > 1:
        return None, "出处同时包含新旧不同分部口径，无法确认唯一可比值（口径不同）"

    scaled_vals = [float(f["value"]) * (float(f["unit_scale"]) / model_scale) for f in comparable]
    ref = scaled_vals[0]
    tol = _unit_tolerance(model_scale, ref, per_share=per_share)
    if any(abs(v - ref) > tol for v in scaled_vals[1:]):
        return None, "同一期间在出处中存在多个不一致的数值，无法确认唯一可比值"
    return comparable[0], None


def _match_sec_supplementary_facts(
    cell: Mapping[str, Any],
    sec_facts: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return SEC XBRL facts matching ``cell`` ONLY when cell cites that SEC report AND period dates are explicit."""
    cite = cell.get("citation") or {}
    if cite.get("source_kind") != "sec_filing":
        return []
    mkey = str(cell.get("metric_key") or "")
    exp_start = cite.get("explicit_start")
    exp_end = cite.get("explicit_end")
    has_explicit_fy = isinstance(cell.get("sheet_fy_end_month"), int)
    cited_forms = {str(x).upper() for x in (cite.get("sec_forms") or []) if str(x).strip()}

    if not (exp_end or has_explicit_fy):
        # Neither explicit start/end dates nor explicit workbook fiscal_year_end_month -> do NOT use SEC XBRL
        return []

    matched: list[dict[str, Any]] = []
    for f in sec_facts:
        if f.get("metric_key") != mkey:
            continue
        # If the cell cites a specific SEC form (e.g. 10-Q / 20-F), bind to that form family
        if cited_forms:
            f_form_raw = str(f.get("form") or "").strip().upper()
            f_form_base = f_form_raw.removesuffix("/A")
            if f_form_base and f_form_base not in cited_forms:
                continue
        if exp_end:
            f_end = f.get("end")
            f_start = f.get("start")
            if f_end != exp_end:
                continue
            if exp_start and f_start != exp_start:
                continue
            matched.append(f)
        elif has_explicit_fy and f.get("period") == cell.get("period"):
            matched.append(f)
    return matched


def _quote_verified_in_docs(quote: str | None, opened_docs: Sequence[dict[str, Any]]) -> bool:
    """Return True iff ``quote`` (whitespace-normalized) appears verbatim inside an opened cited doc."""
    q_norm = re.sub(r"\s+", " ", str(quote or "").strip()).lower()
    if len(q_norm) < 4:
        return False
    for d in opened_docs:
        d_txt = re.sub(r"\s+", " ", str(d.get("text") or "")).lower()
        if q_norm in d_txt:
            return True
    return False


def _verify_one_cell(
    cell: dict[str, Any],
    *,
    docs: Sequence[dict[str, Any]],
    sec_facts: Sequence[dict[str, Any]],
    extra_facts: Sequence[dict[str, Any]],
    sources_unavailable: list[str],
) -> dict[str, Any]:
    """Verify one extracted historical cell strictly against its model-annotated citation (hint-only).

    Produces three verdicts only:
    - ``MATCH``: found in cited source original text (or SEC structured data when cited source is that SEC report) and consistent.
    - ``POSSIBLE_MISMATCH``: found in cited source original text and differs beyond tolerance (never produced by SEC alone; never triggers auto-remodel).
    - ``MISSING_EVIDENCE``: everything else.
    """
    mkey = cell["metric_key"]
    period = cell["period"]
    fy = cell["fy"]
    quarter = cell["quarter"]
    model_val = float(cell["value"])
    model_scale = float(cell["unit_scale"]) if cell.get("unit_scale") is not None else 1.0
    per_share = bool(cell["per_share"])
    cite = cell.get("citation") or {}

    def _make_item(
        verdict: str,
        *,
        expected_value: float | None = None,
        disclosed_value: float | None = None,
        disclosed_unit_scale: float | None = None,
        mismatch_type: str | None = None,
        check_type: str = "citation_direct",
        source: str = "",
        quote: str = "",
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
            "model_unit_scale": cell.get("unit_scale"),
            "expected_value": expected_value,
            "disclosed_value": disclosed_value,
            "disclosed_unit_scale": disclosed_unit_scale,
            "verdict": verdict,
            "mismatch_type": mismatch_type,
            "check_type": check_type,
            "source": source,
            "citation_note": cite.get("raw_note") or "",
            "quote": str(quote or "").strip()[:280],
            "segment_basis": cell.get("segment_basis"),
            "reason": reason,
        }

    # 1. No source citation annotated by model -> MISSING_EVIDENCE
    if not cite.get("has_citation"):
        return _make_item(
            "MISSING_EVIDENCE",
            source="none",
            reason=f"模型未标注 {period}「{cell['label']}」的出处（最右备注列与出处记录均缺失），记为缺证据",
        )

    # 2. Strictly match cited source documents
    opened_docs, unopenable_docs = _match_source_documents_for_cell(cell, docs)
    sec_eligible = cite.get("source_kind") == "sec_filing"
    sec_hits = _match_sec_supplementary_facts(cell, sec_facts) if sec_eligible else []

    if not opened_docs and unopenable_docs and not sec_hits:
        errs = "; ".join(str(d.get("error") or d.get("id")) for d in unopenable_docs)
        return _make_item(
            "MISSING_EVIDENCE",
            source=str(unopenable_docs[0].get("id") or cite.get("stripped_note")),
            reason=f"模型标注的出处无法打开（{errs}），记为缺证据",
        )

    # Collect candidate facts from the strictly matched opened source document(s)
    doc_facts: list[dict[str, Any]] = []
    for doc in opened_docs:
        for sf in doc.get("facts") or ():
            if sf.get("metric_key") == mkey and sf.get("period") == period:
                doc_facts.append(sf)
        if doc.get("text"):
            doc_facts.extend(_extract_facts_from_source_text(doc, cell))

    # Include extra facts (research_host / assist) ONLY when strictly bound to the cited source
    # (exact doc id / exact normalized path / exact normalized URL), and for assist-extracted
    # facts require a verifiable verbatim quote in the matched opened document text.
    matched_doc_ids = {str(d.get("id") or "").strip().lower() for d in opened_docs if d.get("id")}
    matched_doc_paths = {_norm_rel(str(d.get("path") or "")).lower() for d in opened_docs if d.get("path")}
    matched_doc_urls = {_norm_url(str(d.get("url") or "")) for d in opened_docs if d.get("url")}
    cited_paths = {_norm_rel(p).lower() for p in (cite.get("referenced_paths") or []) if _norm_rel(p)}
    cited_urls = {_norm_url(u) for u in (cite.get("referenced_urls") or []) if _norm_url(u)}
    all_bound_ids = matched_doc_ids
    all_bound_paths = matched_doc_paths | cited_paths
    all_bound_urls = matched_doc_urls | cited_urls

    for ef in extra_facts:
        if ef.get("metric_key") != mkey or ef.get("period") != period:
            continue
        ef_src = str(ef.get("source") or "").strip().lower()
        ef_cit = str(ef.get("citation") or "").strip()
        ef_cit_low = ef_cit.lower()
        ef_doc_id = str(ef.get("doc_id") or "").strip().lower()
        ef_path = _norm_rel(str(ef.get("path") or "")).lower()
        ef_url = _norm_url(str(ef.get("url") or "")) or (_norm_url(ef_cit) if ef_cit_low.startswith(("http://", "https://")) else "")

        bound_ok = bool(
            (ef_doc_id and ef_doc_id in all_bound_ids)
            or (ef_cit_low and ef_cit_low in all_bound_ids)
            or (ef_path and ef_path in all_bound_paths)
            or (ef_cit_low and _norm_rel(ef_cit_low) in all_bound_paths)
            or (ef_url and ef_url in all_bound_urls)
        )
        if not bound_ok:
            continue
        if ef_src == "filing_citation":
            if not _quote_verified_in_docs(ef.get("quote"), opened_docs) or not _quote_contains_value(
                ef.get("quote"), float(ef["value"])
            ):
                continue
        doc_facts.append(ef)

    incomparable_reasons: list[str] = []

    # 3. Direct comparison against cited document facts FIRST (before any cumulative derived diff)
    doc_comp: list[dict[str, Any]] = []
    for f in doc_facts:
        ok_c, reason_c = _check_fact_comparability(cell, f)
        if ok_c:
            doc_comp.append(f)
        elif reason_c:
            incomparable_reasons.append(reason_c)

    sec_comp: list[dict[str, Any]] = []
    for f in sec_hits:
        ok_c, reason_c = _check_fact_comparability(cell, f)
        if ok_c:
            sec_comp.append(f)
        elif reason_c:
            incomparable_reasons.append(reason_c)

    primary_hit: dict[str, Any] | None = None
    sec_hit: dict[str, Any] | None = None
    if doc_comp:
        primary_hit, p_err = _select_unambiguous_fact(doc_comp, model_scale=model_scale, per_share=per_share)
        if primary_hit is None:
            return _make_item(
                "MISSING_EVIDENCE",
                source=str(opened_docs[0].get("id")) if opened_docs else cite.get("stripped_note", ""),
                reason=f"缺证据：{p_err or '出处中存在冲突数值'}",
            )
    if sec_comp:
        sec_hit, s_err = _select_unambiguous_fact(sec_comp, model_scale=model_scale, per_share=per_share)
        if sec_hit is None and primary_hit is None and s_err:
            incomparable_reasons.append(s_err)

    # 4. If no direct primary text hit, check cumulative-to-single-quarter derived diff for additive flow metrics
    if (
        primary_hit is None
        and cell["period_kind"] == "quarter"
        and fy is not None
        and quarter in (2, 3, 4)
        and mkey in _ADDITIVE_FLOW_METRICS
        and not per_share
        and cell.get("derived_hint")
    ):
        pair_periods = (
            (f"6M{fy}", f"1Q{fy % 100:02d}")
            if quarter == 2
            else ((f"9M{fy}", f"6M{fy}") if quarter == 3 else (f"FY{fy}", f"9M{fy}"))
        )
        primary_src_facts: list[dict[str, Any]] = []
        for doc in opened_docs:
            primary_src_facts.extend(doc.get("facts") or ())

        def _try_derived(source_facts: Sequence[dict[str, Any]], *, sec_only: bool) -> dict[str, Any] | None:
            end_raw = [f for f in source_facts if f.get("metric_key") == mkey and f.get("period") == pair_periods[0]]
            prev_raw = [f for f in source_facts if f.get("metric_key") == mkey and f.get("period") == pair_periods[1]]
            end_c = [f for f in end_raw if _check_fact_comparability(cell, f)[0]]
            prev_c = [f for f in prev_raw if _check_fact_comparability(cell, f)[0]]
            if not (end_c and prev_c):
                return None
            end_auth, end_err = _select_unambiguous_fact(end_c, model_scale=model_scale, per_share=False)
            prev_auth, prev_err = _select_unambiguous_fact(prev_c, model_scale=model_scale, per_share=False)
            if not (end_auth and prev_auth):
                if end_err:
                    incomparable_reasons.append(end_err)
                if prev_err:
                    incomparable_reasons.append(prev_err)
                return None
            same_basis = (
                end_auth.get("currency") == prev_auth.get("currency")
                and end_auth.get("accounting_basis") == prev_auth.get("accounting_basis")
                and end_auth.get("segment_basis") == prev_auth.get("segment_basis")
                and (not end_auth.get("start") or not prev_auth.get("start") or end_auth.get("start") == prev_auth.get("start"))
                and (not end_auth.get("concept") or not prev_auth.get("concept") or end_auth.get("concept") == prev_auth.get("concept"))
            )
            if not same_basis:
                incomparable_reasons.append("累计两端口径或财年起点不一致，无法做拆季核验")
                return None
            end_in_m = float(end_auth["value"]) * (float(end_auth["unit_scale"]) / model_scale)
            prev_in_m = float(prev_auth["value"]) * (float(prev_auth["unit_scale"]) / model_scale)
            expected_q = end_in_m - prev_in_m
            tol = _unit_tolerance(model_scale, expected_q, per_share=False)
            cite_str = f"{end_auth['citation']} ({pair_periods[0]}={end_in_m:,.2f}) - {prev_auth['citation']} ({pair_periods[1]}={prev_in_m:,.2f})"
            end_q = _window_quote_around_value(str(end_auth.get("quote") or ""), float(end_auth["value"]), max_chars=135)
            prev_q = _window_quote_around_value(str(prev_auth.get("quote") or ""), float(prev_auth["value"]), max_chars=135)
            q_excerpt = " ; ".join(p for p in (end_q, prev_q) if p)
            if abs(model_val - expected_q) <= tol:
                return _make_item(
                    "MATCH",
                    expected_value=round(expected_q, 6),
                    disclosed_value=round(expected_q, 6),
                    disclosed_unit_scale=model_scale,
                    check_type="derived_quarter_diff_sec" if sec_only else "derived_quarter_diff",
                    source=cite_str,
                    quote=q_excerpt,
                    reason=f"累计拆单季核对一致：{pair_periods[0]} - {pair_periods[1]} = {expected_q:,.2f}，模型值为 {model_val:,.2f}",
                )
            if sec_only:
                # SEC structured data alone NEVER emits POSSIBLE_MISMATCH
                return _make_item(
                    "MISSING_EVIDENCE",
                    expected_value=round(expected_q, 6),
                    disclosed_value=round(expected_q, 6),
                    disclosed_unit_scale=model_scale,
                    check_type="derived_quarter_diff_sec",
                    source=cite_str,
                    quote=q_excerpt,
                    reason=(
                        f"缺证据（未读到可比原文；SEC 结构化累计差分参考值为 {expected_q:,.2f}，"
                        f"模型值为 {model_val:,.2f}，仅供人工参考）"
                    ),
                )
            both_quotes_ok = (
                bool(end_q)
                and bool(prev_q)
                and _quote_contains_value(end_q, float(end_auth["value"]))
                and _quote_contains_value(prev_q, float(prev_auth["value"]))
                and _quote_contains_value(q_excerpt[:280], float(end_auth["value"]))
                and _quote_contains_value(q_excerpt[:280], float(prev_auth["value"]))
            )
            if not both_quotes_ok:
                return _make_item(
                    "MISSING_EVIDENCE",
                    expected_value=round(expected_q, 6),
                    disclosed_value=round(expected_q, 6),
                    disclosed_unit_scale=model_scale,
                    check_type="derived_quarter_diff",
                    source=cite_str,
                    quote=q_excerpt,
                    reason=(
                        f"缺证据：累计拆单季原文摘录缺失或未包含被比较的披露数值，"
                        f"不判为 POSSIBLE_MISMATCH（参考值 {expected_q:,.2f}，模型值 {model_val:,.2f}）"
                    ),
                )
            unit_ratio = _is_power_of_ten_mismatch(model_val, expected_q)
            if unit_ratio is not None:
                return _make_item(
                    "POSSIBLE_MISMATCH",
                    expected_value=round(expected_q, 6),
                    disclosed_value=round(expected_q, 6),
                    disclosed_unit_scale=model_scale,
                    mismatch_type="unit_mismatch",
                    check_type="derived_quarter_diff",
                    source=cite_str,
                    quote=q_excerpt,
                    reason=(
                        f"待核对：累计拆单季可能存在量纲差异（约 {unit_ratio:g}x）："
                        f"{pair_periods[0]} - {pair_periods[1]} 折算为 {expected_q:,.2f}，模型值为 {model_val:,.2f}"
                    ),
                )
            return _make_item(
                "POSSIBLE_MISMATCH",
                expected_value=round(expected_q, 6),
                disclosed_value=round(expected_q, 6),
                disclosed_unit_scale=model_scale,
                mismatch_type="derived_quarter_diff_error",
                check_type="derived_quarter_diff",
                source=cite_str,
                quote=q_excerpt,
                reason=(
                    f"待核对：累计拆单季数值不同：{pair_periods[0]} ({end_in_m:,.2f}) - "
                    f"{pair_periods[1]} ({prev_in_m:,.2f}) = {expected_q:,.2f}，模型值为 {model_val:,.2f}"
                ),
            )

        derived_res = _try_derived(primary_src_facts, sec_only=False)
        if derived_res is not None:
            return derived_res
        if sec_eligible and isinstance(cell.get("sheet_fy_end_month"), int):
            sec_derived_res = _try_derived(sec_facts, sec_only=True)
            if sec_derived_res is not None:
                return sec_derived_res

    # 5. Neither primary text fact nor usable SEC structured fact found -> MISSING_EVIDENCE
    if primary_hit is None and sec_hit is None:
        cell_seg_b = cell.get("segment_basis")
        if cell_seg_b and opened_docs:
            doc_sbs = {d.get("segment_basis") for d in opened_docs if d.get("segment_basis")}
            if doc_sbs and cell_seg_b not in doc_sbs:
                incomparable_reasons.append("口径不同：模型分部列口径与所对照出处分部口径不同")
        if not opened_docs and not sec_hits:
            if sec_eligible and not (cite.get("explicit_start") or cite.get("explicit_end") or cell.get("sheet_fy_end_month")):
                incomparable_reasons.append("出处为 SEC 定期报告但未明确期间起止或财年截止月，且未提供本地原文")
            else:
                incomparable_reasons.append(f"未找到与模型出处「{cite.get('stripped_note')}」精确匹配的可打开原文")
        elif not doc_facts and not sec_hits:
            incomparable_reasons.append(f"在出处原文中未确认 {period}「{cell['label']}」的唯一可比数字")
        detail = "；".join(dict.fromkeys(incomparable_reasons))
        if sources_unavailable and not detail:
            detail = f"不可用来源：{'; '.join(sources_unavailable)}"
        return _make_item(
            "MISSING_EVIDENCE",
            source=str(opened_docs[0].get("id")) if opened_docs else (cite.get("stripped_note") or "none"),
            reason=f"缺证据：{detail}",
        )

    # 6. SEC structured data ONLY (no primary cited text found):
    #    Can ONLY establish MATCH when cited source is that SEC report; NEVER emits POSSIBLE_MISMATCH!
    if primary_hit is None and sec_hit is not None:
        expected = float(sec_hit["value"]) * (float(sec_hit["unit_scale"]) / model_scale)
        tol = _unit_tolerance(model_scale, expected, per_share=per_share)
        sec_src = str(sec_hit["citation"])
        sec_quote = str(sec_hit.get("quote") or sec_src)
        if abs(model_val - expected) <= tol:
            return _make_item(
                "MATCH",
                expected_value=round(expected, 6),
                disclosed_value=float(sec_hit["value"]),
                disclosed_unit_scale=float(sec_hit["unit_scale"]),
                check_type="sec_crosscheck",
                source=sec_src,
                quote=sec_quote,
                reason=f"与所标 SEC 报告结构化数据一致：折算值 {expected:,.2f}，模型值 {model_val:,.2f}（出处：{sec_src}）",
            )
        return _make_item(
            "MISSING_EVIDENCE",
            expected_value=round(expected, 6),
            disclosed_value=float(sec_hit["value"]),
            disclosed_unit_scale=float(sec_hit["unit_scale"]),
            check_type="sec_crosscheck",
            source=sec_src,
            quote=sec_quote,
            reason=(
                f"缺证据（未读到所标 SEC 报告原文；SEC 结构化数据折算参考值为 {expected:,.2f}，"
                f"模型值为 {model_val:,.2f}，SEC 数据不单独判为可能不符，仅供人工参考）"
            ),
        )

    # 7. Primary cited source text fact found
    assert primary_hit is not None
    disclosed_val = float(primary_hit["value"])
    expected = disclosed_val * (float(primary_hit["unit_scale"]) / model_scale)
    tol = _unit_tolerance(model_scale, expected, per_share=per_share)
    quote_txt = _window_quote_around_value(str(primary_hit.get("quote") or ""), disclosed_val, max_chars=280)
    sec_note = ""
    check_kind = "citation_direct"
    src_label = str(primary_hit["citation"])
    if sec_hit is not None:
        s_exp = float(sec_hit["value"]) * (float(sec_hit["unit_scale"]) / model_scale)
        cross_tol = _unit_tolerance(model_scale, expected, per_share=per_share)
        if abs(expected - s_exp) <= cross_tol:
            check_kind = "citation_with_sec_crosscheck"
            src_label = f"{primary_hit['citation']}（SEC 补充核对一致）"
        else:
            sec_note = f"（附注：SEC 结构化参考值为 {s_exp:,.2f}）"

    if abs(model_val - expected) <= tol:
        return _make_item(
            "MATCH",
            expected_value=round(expected, 6),
            disclosed_value=disclosed_val,
            disclosed_unit_scale=float(primary_hit["unit_scale"]),
            check_type=check_kind,
            source=src_label,
            quote=quote_txt,
            reason=f"与出处原文一致：原文折算值 {expected:,.2f}，模型值 {model_val:,.2f}（出处：{src_label}）{sec_note}",
        )

    if not _quote_contains_value(quote_txt, disclosed_val):
        return _make_item(
            "MISSING_EVIDENCE",
            expected_value=round(expected, 6),
            disclosed_value=disclosed_val,
            disclosed_unit_scale=float(primary_hit["unit_scale"]),
            check_type=check_kind,
            source=src_label,
            quote=quote_txt,
            reason=(
                f"缺证据：原文摘录缺失或未包含被比较的披露数值（{disclosed_val:g}），"
                f"不判为 POSSIBLE_MISMATCH（出处：{src_label}）{sec_note}"
            ),
        )

    unit_ratio = _is_power_of_ten_mismatch(model_val, expected)
    if unit_ratio is not None:
        return _make_item(
            "POSSIBLE_MISMATCH",
            expected_value=round(expected, 6),
            disclosed_value=disclosed_val,
            disclosed_unit_scale=float(primary_hit["unit_scale"]),
            mismatch_type="unit_mismatch",
            check_type=check_kind,
            source=src_label,
            quote=quote_txt,
            reason=(
                f"待核对：可能存在单位/量纲差异（模型值约为出处折算值的 {unit_ratio:g} 倍）："
                f"模型写入 {model_val:,.2f}（模型量纲 {model_scale:g}），出处折算为 {expected:,.2f}（出处：{src_label}）{sec_note}"
            ),
        )
    return _make_item(
        "POSSIBLE_MISMATCH",
        expected_value=round(expected, 6),
        disclosed_value=disclosed_val,
        disclosed_unit_scale=float(primary_hit["unit_scale"]),
        mismatch_type="value_mismatch",
        check_type=check_kind,
        source=src_label,
        quote=quote_txt,
        reason=(
            f"待核对：模型值与出处原文数值不同：模型写入 {model_val:,.2f}，"
            f"出处原文折算为 {expected:,.2f}（差额 {model_val - expected:+,.2f}，出处：{src_label}）{sec_note}"
        ),
    )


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
                    "segment_basis": {"type": "string"},
                    "share_basis": {"type": "string"},
                    "eps_type": {"type": "string"},
                    "citation": {"type": "string"},
                    "quote": {"type": "string"},
                },
                "required": ["metric_key", "period", "value", "citation", "quote"],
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
    """Locate cited numbers in opened press-release/presentation/filing snippets via ``assist_json``."""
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
            "segment_basis": c.get("segment_basis"),
            "citation_note": (c.get("citation") or {}).get("stripped_note"),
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
        "从给定的出处原文片段（财报、业绩新闻稿、投资者演示、电话会纪要等）中，仅提取明确出现且期间、单位清晰的历史数字与出处引文。"
        "原样填写原文数值、unit_scale（例如十亿填 1000000000、亿填 100000000、百万填 1000000、千元填 1000、每股填 1）、"
        "currency（USD/CNY/HKD 等，未明确时留空）、accounting_basis（gaap/ifrs/non_gaap，未明确时留空）与 segment_basis（new_restated/old_original，未涉及时留空）。"
        "原文未明确出现的项目不输出。"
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
            nf = _normalize_structured_fact(item, default_source="filing_citation")
            if nf is not None:
                out.append(nf)
    return out


def _render_audit_md(report: dict[str, Any]) -> str:
    counts = report["counts"]
    lines = [
        f"# 财务模型历史数字核验报告（{report['ticker']}）",
        "",
        f"- **模型文件**：`{report['model_path']}`",
        f"- **model_sha256**：`{report['model_sha256']}`",
        f"- **运行形态**：`{report['profile']}`",
        "- **核验方式**：按模型标注出处逐项核对原文（仅提示、不触发自动改模；SEC 结构化数据仅在所标出处为该 SEC 报告且期间明确时用于判定 MATCH）",
        f"- **已启用披露来源**：{', '.join(report['sources_enabled']) or '无'}",
        f"- **实际命中来源**：{', '.join(report['sources_used']) or '无'}",
        f"- **核验汇总**：MATCH = `{counts['MATCH']}` | POSSIBLE_MISMATCH = `{counts['POSSIBLE_MISMATCH']}` | MISSING_EVIDENCE = `{counts['MISSING_EVIDENCE']}`",
    ]
    if report.get("sources_unavailable"):
        lines.append(f"- **不可用来源说明**：{'; '.join(report['sources_unavailable'])}")
    if report.get("unrecognized_columns"):
        lines.append(f"- **未识别期间列（已跳过核验）**：{', '.join(report['unrecognized_columns'])}")
    if report.get("skipped_reconciliation_rows"):
        lines.append(f"- **重叠期对账行（已跳过逐格核验）**：{', '.join(report['skipped_reconciliation_rows'])}")
    items = report.get("items") or []
    pm_items = [it for it in items if isinstance(it, Mapping) and it.get("verdict") == "POSSIBLE_MISMATCH"]
    if pm_items:
        lines.extend(["", "## 待核对差异明细（POSSIBLE_MISMATCH）"])
        for it in pm_items:
            lines.append(f"- {_format_possible_mismatch_line(it)}")
    lines.extend(
        [
            "",
            "## 完整核验明细",
            "| 工作表与单元格 | 期间 | 行项 | 模型值 | 原文折算值 | 核验结论 | 所标出处 | 原文摘录与说明 |",
            "|---|---|---|---:|---:|---|---|---|",
        ]
    )
    if not items:
        lines.append("| - | - | 无待核验历史实数格 | - | - | MISSING_EVIDENCE | - | 本轮未检测到需核验的历史实数格 |")
    else:
        for it in items:
            exp_s = f"{it['expected_value']:,.2f}" if it.get("expected_value") is not None else "N/A"
            mod_s = f"{it['model_value']:,.2f}"
            verdict = it["verdict"]
            cite_s = str(it.get("citation_note") or it.get("source") or "-").replace("|", "\\|").replace("\n", " ")
            quote_s = str(it.get("quote") or "").replace("|", "\\|").replace("\n", " ")
            reason = str(it.get("reason") or "").replace("|", "\\|").replace("\n", " ")
            detail = f"{reason}（摘录：{quote_s}）" if quote_s else reason
            lines.append(
                f"| `{it['sheet']}!{it['cell']}` | {it['period']} | {it['label']} | {mod_s} | {exp_s} | {verdict} | {cite_s} | {detail} |"
            )
    lines.append("")
    return "\n".join(lines)


def _format_possible_mismatch_line(it: Mapping[str, Any]) -> str:
    """Format a POSSIBLE_MISMATCH item with cell, cited source, model value, source value, and excerpt."""
    cell_ref = f"`{it.get('sheet')}!{it.get('cell')}`"
    period = str(it.get("period") or "")
    label = str(it.get("label") or "")
    cite = str(it.get("citation_note") or it.get("source") or "未标出处").strip()
    mod_v = it.get("model_value")
    exp_v = it.get("expected_value")
    mod_s = f"{float(mod_v):,.2f}" if isinstance(mod_v, (int, float)) else str(mod_v)
    exp_s = f"{float(exp_v):,.2f}" if isinstance(exp_v, (int, float)) else "N/A"
    quote_s = str(it.get("quote") or "").strip().replace("\n", " ")
    if len(quote_s) > 180:
        quote_s = quote_s[:177] + "..."
    excerpt_part = f" | 原文摘录：{quote_s}" if quote_s else ""
    return (
        f"{cell_ref}（{period} {label}）| 所标出处：{cite} | 模型值：{mod_s} | 原文折算值：{exp_s}{excerpt_part}"
    )


async def run_check_model_numbers(
    *,
    model_path: str,
    ticker: str,
    research_dir: str,
    backend: Any,
    coord_map_path: str | None = None,
    filing_paths: Sequence[str] | None = None,
    target_cells: Sequence[str] | None = None,
    mode: str = "auto",
    workspace_id: str | None = None,
    user_id: str | None = None,
    thread_id: str | None = None,
    provenance_records: Mapping[str, Mapping[str, Any]] | None = None,
    sec_facts: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    sec_fetcher: Callable[[str], Awaitable[tuple[list[dict[str, Any]], str | None]]] | None = None,
    research_host_facts: Sequence[Mapping[str, Any]] | None = None,
    research_host_fetcher: Callable[[str], Awaitable[tuple[list[dict[str, Any]], str | None]]] | None = None,
    url_fetcher: Callable[[str], Awaitable[tuple[str | None, str | None]]] | None = None,
    assist_fn: Any = None,
) -> dict[str, Any]:
    """Verify historical actuals in ``model_path`` by checking each cell's annotated source citation (hint-only)."""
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
            "counts": {"MATCH": 0, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 0},
            "match_count": 0,
            "possible_mismatch_count": 0,
            "missing_evidence_count": 0,
            "possible_mismatch_items": [],
            "possible_mismatch_details": [],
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
        target_cells=target_cells,
    )
    model_fy_end = wb_meta.get("fiscal_year_end_month")

    profile_name = resolve_profile().value
    sources_enabled: list[str] = ["workspace_filings", "provenance", "web_url"]
    sources_used: list[str] = []
    sources_unavailable: list[str] = []
    docs: list[dict[str, Any]] = []
    sec_norm_facts: list[dict[str, Any]] = []
    extra_facts: list[dict[str, Any]] = []

    # 1. Gather workspace source paths: explicit filing_paths + auto-discovered + paths cited by cells
    ws_paths: list[str] = []
    seen_ws: set[str] = set()
    for p in list(filing_paths or ()):
        np = _norm_rel(str(p))
        if np and np not in seen_ws:
            seen_ws.add(np)
            ws_paths.append(np)
    if not ws_paths:
        for np in await _discover_workspace_filing_paths(backend):
            if np not in seen_ws:
                seen_ws.add(np)
                ws_paths.append(np)
    for c in cells:
        for rp in (c.get("citation") or {}).get("referenced_paths") or ():
            np = _norm_rel(rp)
            if np and np not in seen_ws:
                seen_ws.add(np)
                ws_paths.append(np)

    for rel_p in ws_paths:
        doc = await _load_one_workspace_document(
            backend,
            rel_p,
            fiscal_year_end_month=model_fy_end,
        )
        docs.append(doc)
    if any(d.get("opened") for d in docs):
        sources_used.append("workspace_filings")

    # 2. Server provenance_records
    eff_prov = provenance_records
    if eff_prov is None and workspace_id:
        try:
            from src.dalton.publish.service import _load_workspace_provenance

            eff_prov = await _load_workspace_provenance(workspace_id, initial_limit=60, max_limit=120)
        except Exception as exc:
            sources_unavailable.append(f"provenance不可用({type(exc).__name__})")
            eff_prov = {}
    prov_docs = _load_provenance_documents(eff_prov)
    if prov_docs:
        docs.extend(prov_docs)
        if any(d.get("opened") for d in prov_docs):
            sources_used.append("provenance")

    # 3. Cited web URLs not already covered by provenance_records (wired to controlled web fetch by default)
    eff_url_fetcher = url_fetcher or _default_url_fetcher
    known_urls = {_norm_url(str(d.get("url") or "")) for d in docs if d.get("url") and d.get("opened")}
    cited_urls: list[str] = []
    seen_cited_urls: set[str] = set()
    for c in cells:
        for u in (c.get("citation") or {}).get("referenced_urls") or ():
            nu = _norm_url(u)
            if nu and nu not in known_urls and nu not in seen_cited_urls:
                seen_cited_urls.add(nu)
                cited_urls.append(u)
    for u in cited_urls:
        try:
            body, err = await eff_url_fetcher(u)
            if body and body.strip():
                extracted_body = _extract_html_text(body) if "<html" in body.lower() or "<td" in body.lower() else body
                docs.append(
                    {
                        "id": u,
                        "source_type": "web_url",
                        "path": None,
                        "url": u,
                        "title": u,
                        "text": extracted_body[:24000],
                        "facts": [],
                        "segment_basis": _detect_segment_basis(extracted_body[:800]),
                        "opened": True,
                        "error": None,
                    }
                )
                sources_used.append("web_url")
            else:
                docs.append(
                    {
                        "id": u,
                        "source_type": "web_url",
                        "path": None,
                        "url": u,
                        "title": u,
                        "text": "",
                        "facts": [],
                        "segment_basis": None,
                        "opened": False,
                        "error": err or f"网页链接无法打开：{u}",
                    }
                )
        except Exception as exc:
            docs.append(
                {
                    "id": u,
                    "source_type": "web_url",
                    "path": None,
                    "url": u,
                    "title": u,
                    "text": "",
                    "facts": [],
                    "segment_basis": None,
                    "opened": False,
                    "error": f"网页链接读取异常：{exc}",
                }
            )

    # 4. Public dalton_sec (SEC EDGAR companyfacts / XBRL) — SUPPLEMENTARY CROSS-CHECK ONLY:
    #    only fetched when at least one cell explicitly cites an SEC periodic report with explicit period dates.
    has_sec_eligible_cell = any(
        (c.get("citation") or {}).get("source_kind") == "sec_filing"
        and (
            bool((c.get("citation") or {}).get("explicit_end"))
            or isinstance(c.get("sheet_fy_end_month"), int)
        )
        for c in cells
    )
    if is_mcp_server_enabled_by_capability("dalton_sec"):
        sources_enabled.append("dalton_sec")
        if has_sec_eligible_cell:
            if sec_facts is not None:
                extracted_sec = (
                    _extract_facts_from_sec_companyfacts(
                        sec_facts,
                        ticker=tk,
                        fiscal_year_end_month=model_fy_end,
                    )
                    if isinstance(sec_facts, Mapping)
                    else [
                        nf
                        for x in sec_facts
                        if isinstance(x, Mapping)
                        and (nf := _normalize_structured_fact(x, default_source="dalton_sec")) is not None
                    ]
                )
                if extracted_sec:
                    sources_used.append("dalton_sec")
                    sec_norm_facts.extend(extracted_sec)
            elif sec_fetcher is not None:
                try:
                    fetched_sec, sec_err = await sec_fetcher(tk)
                    normed = [
                        nf
                        for x in (fetched_sec or ())
                        if isinstance(x, Mapping)
                        and (nf := _normalize_structured_fact(x, default_source="dalton_sec")) is not None
                    ]
                    if normed:
                        sources_used.append("dalton_sec")
                        sec_norm_facts.extend(normed)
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
                    sec_norm_facts.extend(fetched_sec)
                elif sec_err:
                    sources_unavailable.append(sec_err)

    # 5. Everflow-only research host connectors (strictly capability-gated)
    research_host_allowed = has_capability(CapabilityId.RESEARCHDATA_BRIDGE) or has_capability(
        CapabilityId.CN_HK
    )
    if research_host_allowed:
        sources_enabled.append("research_host")
        if research_host_facts is not None:
            rh_list = [
                nf
                for x in research_host_facts
                if isinstance(x, Mapping)
                and (nf := _normalize_structured_fact(x, default_source="research_host")) is not None
            ]
            if rh_list:
                sources_used.append("research_host")
                extra_facts.extend(rh_list)
        elif research_host_fetcher is not None:
            try:
                fetched_rh, rh_err = await research_host_fetcher(tk)
                normed_rh = [
                    nf
                    for x in (fetched_rh or ())
                    if isinstance(x, Mapping)
                    and (nf := _normalize_structured_fact(x, default_source="research_host")) is not None
                ]
                if normed_rh:
                    sources_used.append("research_host")
                    extra_facts.extend(normed_rh)
                elif rh_err:
                    sources_unavailable.append(rh_err)
            except Exception as exc:
                sources_unavailable.append(f"研究宿主连接器不可用({exc})")
        elif any((c.get("citation") or {}).get("has_citation") for c in cells):
            fetched_rh, rh_err = await _fetch_default_research_host_facts(tk)
            if fetched_rh:
                sources_used.append("research_host")
                extra_facts.extend(fetched_rh)
            elif rh_err:
                sources_unavailable.append(rh_err)

    # 6. Optional assist citation extraction on opened text snippets for cells that have citations
    opened_snippets = [
        {"source": str(d.get("id") or d.get("title") or ""), "text": str(d.get("text") or "")}
        for d in docs
        if d.get("opened") and str(d.get("text") or "").strip()
    ]
    cited_cells = [c for c in cells if (c.get("citation") or {}).get("has_citation")]
    if opened_snippets and cited_cells:
        if assist_fn is not None:
            try:
                raw_assist = await assist_fn(
                    ticker=tk,
                    cells=cited_cells,
                    snippets=opened_snippets,
                )
                if isinstance(raw_assist, list) and raw_assist:
                    normed_a = [
                        nf
                        for f in raw_assist
                        if isinstance(f, Mapping)
                        and (nf := _normalize_structured_fact(f, default_source="filing_citation")) is not None
                    ]
                    if normed_a:
                        extra_facts.extend(normed_a)
                        sources_used.append("filing_citation")
            except Exception as exc:
                sources_unavailable.append(f"引文提取不可用({exc})")
        elif user_id:
            try:
                assist_facts = await _default_assist_extract_facts(
                    ticker=tk,
                    cells=cited_cells,
                    snippets=opened_snippets,
                    user_id=user_id,
                    workspace_id=workspace_id,
                    thread_id=thread_id,
                )
                if assist_facts:
                    extra_facts.extend(assist_facts)
                    sources_used.append("filing_citation")
            except Exception as exc:
                sources_unavailable.append(f"引文提取不可用({exc})")

    items: list[dict[str, Any]] = []
    counts = {"MATCH": 0, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 0}
    possible_mismatch_items: list[str] = []
    possible_mismatch_details: list[dict[str, Any]] = []
    missing_items: list[str] = []

    for cell in cells:
        verdict_item = _verify_one_cell(
            cell,
            docs=docs,
            sec_facts=sec_norm_facts,
            extra_facts=extra_facts,
            sources_unavailable=sources_unavailable,
        )
        items.append(verdict_item)
        v = verdict_item["verdict"]
        counts[v] = counts.get(v, 0) + 1
        if v == "POSSIBLE_MISMATCH":
            possible_mismatch_items.append(_format_possible_mismatch_line(verdict_item))
            possible_mismatch_details.append(
                {
                    "sheet": verdict_item["sheet"],
                    "cell": verdict_item["cell"],
                    "period": verdict_item["period"],
                    "label": verdict_item["label"],
                    "citation_note": verdict_item.get("citation_note") or "",
                    "source": verdict_item.get("source") or "",
                    "model_value": verdict_item.get("model_value"),
                    "expected_value": verdict_item.get("expected_value"),
                    "disclosed_value": verdict_item.get("disclosed_value"),
                    "quote": verdict_item.get("quote") or "",
                    "reason": verdict_item.get("reason") or "",
                }
            )
        elif v == "MISSING_EVIDENCE":
            brief = f"`{verdict_item['sheet']}!{verdict_item['cell']}`（{verdict_item['period']} {verdict_item['label']}）：{verdict_item['reason']}"
            missing_items.append(brief)

    report: dict[str, Any] = {
        "schema_version": 3,
        "hint_only": True,
        "ticker": tk,
        "model_path": norm_model_path,
        "model_sha256": model_sha256,
        "mode": wb_meta["mode"],
        "scope_expanded": bool(wb_meta.get("scope_expanded")),
        "profile": profile_name,
        "sources_enabled": sources_enabled,
        "sources_used": list(dict.fromkeys(sources_used)),
        "sources_unavailable": list(dict.fromkeys(sources_unavailable)),
        "unrecognized_columns": list(wb_meta.get("unrecognized_columns") or []),
        "skipped_reconciliation_rows": list(wb_meta.get("skipped_reconciliation_rows") or []),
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
            "match_count": counts["MATCH"],
            "possible_mismatch_count": counts["POSSIBLE_MISMATCH"],
            "missing_evidence_count": counts["MISSING_EVIDENCE"],
            "possible_mismatch_items": possible_mismatch_items,
            "possible_mismatch_details": possible_mismatch_details,
            "missing_evidence_items": missing_items,
            "sources_enabled": sources_enabled,
            "sources_used": report["sources_used"],
            "sources_unavailable": report["sources_unavailable"],
        }

    summary = (
        f"历史数字核验完成（{tk}，sha256={model_sha256[:12]}，仅提示不自动改模）："
        f"MATCH={counts['MATCH']}、POSSIBLE_MISMATCH={counts['POSSIBLE_MISMATCH']}、MISSING_EVIDENCE={counts['MISSING_EVIDENCE']}，"
        f"报告已写入 {audit_md_path} 与 {audit_json_path}。"
    )
    return {
        "ok": True,
        "model_path": norm_model_path,
        "model_sha256": model_sha256,
        "audit_json_path": audit_json_path,
        "audit_md_path": audit_md_path,
        "counts": counts,
        "match_count": counts["MATCH"],
        "possible_mismatch_count": counts["POSSIBLE_MISMATCH"],
        "missing_evidence_count": counts["MISSING_EVIDENCE"],
        "possible_mismatch_items": possible_mismatch_items,
        "possible_mismatch_details": possible_mismatch_details,
        "missing_evidence_items": missing_items,
        "sources_enabled": sources_enabled,
        "sources_used": report["sources_used"],
        "sources_unavailable": report["sources_unavailable"],
        "unrecognized_columns": report["unrecognized_columns"],
        "skipped_reconciliation_rows": report["skipped_reconciliation_rows"],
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
        target_cells: list[str] | None = None,
        mode: str = "auto",
        *,
        config: RunnableConfig,
        tool_call_id: Annotated[str, InjectedToolCallId] = "",
    ) -> str:
        """按模型标注的出处（财报、业绩新闻稿、投资者演示、电话会纪要、上传文件、网页链接等）逐项核对历史实际值原文（只提示、不自动改模）。

        核验结果绑定当前模型的 64 位 SHA-256 哈希，自动写入 `<research_dir>/model_dump/model-audit.json` 与 `model-audit.md`，供独立审查与人工交付核对。
        结果分三类：所标出处原文找到且在容差内一致记 `MATCH`；找到但数值不同记 `POSSIBLE_MISMATCH`（附单元格、所标出处、模型值、原文值与原文摘录）；其余情况记 `MISSING_EVIDENCE`。
        美国证券交易委员会（SEC）结构化数据（companyfacts / XBRL）仅在所标出处为该 SEC 报告且期间明确时用于判定 `MATCH`。分部重述按列口径核对，重叠期对账行自动跳过。
        Returns: JSON 字符串，包含 `ok`、`model_path`、`model_sha256`、`audit_json_path`、`audit_md_path`、`counts`（`MATCH`/`POSSIBLE_MISMATCH`/`MISSING_EVIDENCE`）、`possible_mismatch_items`、`missing_evidence_items` 与 `summary`。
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
            target_cells=target_cells,
            mode=mode,
            workspace_id=workspace_id,
            user_id=user_id,
            thread_id=thread_id,
            url_fetcher=_default_url_fetcher,
        )
        return json.dumps(res, ensure_ascii=False)

    return [_check_model_numbers]


_DEFAULT_MODEL_AUDIT_TOOLS = create_model_audit_tools(None)
check_model_numbers = _DEFAULT_MODEL_AUDIT_TOOLS[0]
