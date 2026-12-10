"""Citation existence checks, unit/formula math, `.xlsx` cell reading, and wide candidate recall (PK.9)."""

from __future__ import annotations

import bisect
import dataclasses
import io
import posixpath
import re
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

from src.dalton.publish.numbers import (
    ExtractedFigure,
    _PERIOD_TOKEN_RE,
    _PerShareUnit,
    extract_figures,
    normalize_period,
)

# Recall-only synonym table (never used for final caliber adjudication).
# Each group contains strictly same-caliber synonyms only (never mix FCF/OCF, cash/debt, DAU/MAU, TP/close price).
DEFAULT_METRIC_ALIASES: dict[str, list[str]] = {
    "revenue": ["revenue", "revenues", "total revenue", "sales", "营收", "总营收", "收入", "营业收入", "总收入", "销售额"],
    "subscription_revenue": ["subscription revenue", "订阅收入", "订阅营收"],
    "arr": ["arr", "annual recurring revenue", "年度经常性收入", "期末arr"],
    "net_new_arr": ["net new arr", "净新增arr"],
    "ad_revenue": ["ad revenue", "advertising revenue", "广告收入", "广告营收", "线上营销收入", "线上营销服务收入"],
    "aws_revenue": ["aws revenue", "aws 收入", "aws 营收", "aws"],
    "cloud_revenue": ["cloud revenue", "google cloud", "云收入", "云业务收入", "azure"],
    "gross_profit": ["gross profit", "毛利", "毛利润"],
    "gross_margin": ["gross margin", "gpm", "毛利率"],
    "operating_income": ["operating income", "ebit", "营业利润", "经营利润", "运营利润"],
    "operating_margin": ["operating margin", "opm", "营业利润率", "经营利润率", "运营利润率"],
    "ebitda": ["ebitda", "adjusted ebitda", "息税折旧摊销前利润"],
    "net_income": ["net income", "net profit", "净利润", "归母净利润", "经调整净利润"],
    "net_margin": ["net margin", "净利率", "净利润率"],
    "eps": ["eps", "diluted eps", "每股收益", "摊薄每股收益", "gaap eps", "non-gaap eps"],
    "capex": ["capex", "capital expenditure", "capital expenditures", "资本开支", "资本支出"],
    "fcf": ["fcf", "free cash flow", "自由现金流"],
    "ocf": ["ocf", "operating cash flow", "经营现金流", "经营活动现金流", "经营性现金流"],
    "cash": ["cash", "cash and cash equivalents", "现金", "现金及现金等价物", "货币资金"],
    "net_cash": ["net cash", "净现金"],
    "total_debt": ["total debt", "有息负债", "总负债", "总债务"],
    "dau": ["dau", "dap", "family dap", "日活", "日活跃用户"],
    "mau": ["mau", "月活", "月活跃用户"],
    "net_retention": ["nrr", "ndr", "net retention", "dollar-based net retention", "净留存"],
    "gross_retention": ["gross retention", "总留存", "续费率", "留存率"],
    "gmv": ["gmv", "gross merchandise volume", "交易总额", "电商gmv"],
    "backlog": ["backlog", "rpo", "remaining performance obligation", "在手订单"],
    "pe": ["p/e", "pe", "市盈率"],
    "ps": ["p/s", "ps", "市销率"],
    "pb": ["p/b", "pb", "市净率"],
    "ev_ebitda": ["ev/ebitda", "企业价值倍数"],
    "ev_sales": ["ev/sales", "ev/revenue"],
    "roe": ["roe", "净资产收益率"],
    "roic": ["roic", "投入资本回报率"],
    "roa": ["roa", "总资产收益率"],
    "dividend": ["dividend", "股息", "分红", "每股股息"],
    "dividend_yield": ["dividend yield", "股息率"],
    "payout_ratio": ["payout ratio", "派息率"],
    "shares": ["shares", "diluted shares", "total shares", "总股本", "股本", "流通股"],
    "target_price": ["target price", "tp", "目标价"],
    "share_price": ["share price", "closing price", "收盘价", "基准价", "股价", "现价"],
    "market_cap": ["market cap", "market capitalization", "市值", "总市值"],
    "irr": ["irr", "内部收益率", "预期回报率"],
    "rd_expense": ["r&d", "research and development", "研发费用", "研发开支", "研发支出", "研发投入"],
    "sm_expense": ["s&m", "sales and marketing", "销售及营销费用", "销售费用", "营销费用"],
    "ga_expense": ["g&a", "general and administrative", "一般及行政费用", "管理费用"],
    "market_share": ["market share", "市场份额", "市占率", "份额"],
}


class _PctNumberFormatUnit(str):
    """Marker subclass of ``str`` indicating ``"pct"`` came from an Excel cell percentage ``number_format``."""

    is_pct_number_format: bool = True
    stored_as_ratio: bool = True


UNIT_BASE: dict[str, tuple[float, str]] = {
    "USD": (1.0, "USD"), "USD_mn": (1e6, "USD"), "USD_100mn": (1e8, "USD"), "USD_bn": (1e9, "USD"),
    "HKD": (1.0, "HKD"), "HKD_mn": (1e6, "HKD"), "HKD_100mn": (1e8, "HKD"), "HKD_bn": (1e9, "HKD"),
    "CNY": (1.0, "CNY"), "CNY_10k": (1e4, "CNY"), "CNY_mn": (1e6, "CNY"), "CNY_100mn": (1e8, "CNY"), "CNY_bn": (1e9, "CNY"),
    "RMB": (1.0, "CNY"), "RMB_10k": (1e4, "CNY"), "RMB_mn": (1e6, "CNY"), "RMB_100mn": (1e8, "CNY"), "RMB_bn": (1e9, "CNY"),
    "元": (1.0, "CNY"), "万元": (1e4, "CNY"), "百万元": (1e6, "CNY"), "亿元": (1e8, "CNY"),
    "TWD": (1.0, "TWD"), "TWD_mn": (1e6, "TWD"), "TWD_100mn": (1e8, "TWD"), "TWD_bn": (1e9, "TWD"),
    "EUR": (1.0, "EUR"), "EUR_mn": (1e6, "EUR"), "EUR_100mn": (1e8, "EUR"), "EUR_bn": (1e9, "EUR"),
    "GBP": (1.0, "GBP"), "GBP_mn": (1e6, "GBP"), "GBP_100mn": (1e8, "GBP"), "GBP_bn": (1e9, "GBP"),
    "JPY": (1.0, "JPY"), "JPY_mn": (1e6, "JPY"), "JPY_100mn": (1e8, "JPY"), "JPY_bn": (1e9, "JPY"),
    "unknown_mn": (1e6, "unknown_currency"), "unknown_100mn": (1e8, "unknown_currency"), "unknown_bn": (1e9, "unknown_currency"),
    "pct": (1.0, "pct"), "%": (1.0, "pct"), "％": (1.0, "pct"), "百分比": (1.0, "pct"), "百分点": (1.0, "pct"), "pp": (1.0, "pct"),
    "bp": (0.01, "pct"), "bps": (0.01, "pct"), "基点": (0.01, "pct"),
    "x": (1.0, "x"), "count": (1.0, "count"), "count_mn": (1e6, "count"),
    "USD_per_share": (1.0, "USD_per_share"), "HKD_per_share": (1.0, "HKD_per_share"), "CNY_per_share": (1.0, "CNY_per_share"),
    "per_share": (1.0, "per_share"), "raw": (1.0, "other"), "other": (1.0, "other"),
}

UNIT_FORMAT_CONFLICT_WARNING = "格式为百分比，单位标签不一致"


@dataclasses.dataclass
class MatchCandidate:
    """A candidate source attached to an audit outcome."""

    kind: str
    id: str
    value: float
    unit: str = ""
    period: str = ""
    why: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "id": self.id, "value": self.value, "unit": self.unit, "period": self.period, "why": self.why}


@dataclasses.dataclass
class MatchOutcome:
    """Audit outcome for a single ExtractedFigure."""

    figure: ExtractedFigure
    matched: bool
    kind: str | None = None
    ref: str | None = None
    excerpt: str = ""
    source_sha256: str = ""
    reason: str | None = None
    hint: str = ""
    candidates: list[MatchCandidate] = dataclasses.field(default_factory=list)
    lock_unverified: bool = False
    unverified_category: str = ""
    broken_ref_keys: list[str] = dataclasses.field(default_factory=list)
    incomplete_reason: str = ""
    allow_judge_fallback: bool = False


def _is_legacy_thesis_evidence(ev: dict[str, Any]) -> bool:
    src = ev.get("source")
    if not isinstance(src, dict):
        return False
    if str(src.get("type") or "").strip().lower() == "legacy_thesis":
        return True
    ref = src.get("ref")
    return isinstance(ref, dict) and str(ref.get("path") or "").strip().replace("\\", "/").startswith("sources/legacy/")


def _extract_evidence_ref_path(ev: dict[str, Any]) -> str:
    src = ev.get("source")
    if not isinstance(src, dict):
        return ""
    ref = src.get("ref")
    return str(ref.get("path") or "").strip() if isinstance(ref, dict) else (ref.strip() if isinstance(ref, str) else "")


def _normalize_vpath(path: str) -> str:
    s = (path or "").replace("\\", "/").strip()
    if not s:
        return ""
    norm = posixpath.normpath(s).lstrip("/")
    return "" if norm == "." else norm


def _is_draft_self_ref(ref_path: str, draft_path: str = "") -> bool:
    norm_ref, norm_draft = _normalize_vpath(ref_path), _normalize_vpath(draft_path)
    if not norm_ref or not norm_draft:
        return False
    draft_base = norm_draft.rsplit("/", 1)[-1]
    return norm_ref == norm_draft or bool(draft_base and norm_ref == f"drafts/{draft_base}")


def _resolve_evidence_ref_body(
    ev: dict[str, Any], evidence_ref_bodies: dict[str, str] | None, *, draft_path: str = ""
) -> tuple[str, str]:
    ref_path = _extract_evidence_ref_path(ev)
    if _is_draft_self_ref(ref_path, draft_path):
        return ref_path, ""
    bodies = evidence_ref_bodies or {}
    norm_ref, eid = _normalize_vpath(ref_path), str(ev.get("id") or "")
    if ref_path and ref_path in bodies:
        return ref_path, str(bodies[ref_path] or "")
    if norm_ref and norm_ref in bodies:
        return ref_path, str(bodies[norm_ref] or "")
    if eid and eid in bodies:
        return ref_path, str(bodies[eid] or "")
    src = ev.get("source")
    ref = src.get("ref") if isinstance(src, dict) else None
    return ref_path, (str(ref.get("body") or ref.get("text") or "") if isinstance(ref, dict) else "")


def _is_draft_provenance_record(prec: dict[str, Any], draft_path: str = "") -> bool:
    if not _normalize_vpath(draft_path):
        return False
    return any(_is_draft_self_ref(str(prec.get(f) or "").strip(), draft_path) for f in ("identifier", "title", "detail"))


def _alias_in_metric(alias_low: str, metric_low: str) -> bool:
    if not alias_low or not metric_low:
        return False
    if alias_low == "cash":
        return bool(re.search(r"(?<![a-z0-9])(?<!net\s)cash(?![a-z0-9])(?!\s+flow\b)", metric_low))
    if alias_low == "现金":
        return bool(re.search(r"(?<!净)现金(?!流)", metric_low))
    prefix = r"(?<![a-z0-9])" if alias_low[0].isascii() and alias_low[0].isalnum() else ""
    suffix = r"(?![a-z0-9])" if alias_low[-1].isascii() and alias_low[-1].isalnum() else ""
    return bool(re.search(f"{prefix}{re.escape(alias_low)}{suffix}", metric_low)) if (prefix or suffix) else (alias_low in metric_low)


def _infer_currency_from_text(text: str) -> str | None:
    s = (text or "").strip().lower()
    if not s:
        return None
    found: set[str] = set()
    if re.search(r"(?:港元|港币|\bhkd\b|hk\$)", s):
        found.add("HKD")
    if re.search(r"(?:美元|\busd\b|us\$|(?<![a-z])\$)", re.sub(r"hk\$", " ", s)):
        found.add("USD")
    if re.search(r"(?:人民币|亿元|百万元|万元|(?<![美港])元/股|\bcny\b|\brmb\b|[¥￥]|(?<![美港多纪单])元(?![素年旦气件]))", s):
        found.add("CNY")
    return next(iter(found)) if len(found) == 1 else None


def _resolve_per_share_currency(unit: str, fallback_currency: str | None = None) -> str | None:
    u_cur = getattr(unit, "currency", None)
    if u_cur in ("USD", "HKD", "CNY"):
        return u_cur
    if isinstance(unit, str):
        if unit in ("USD", "HKD", "CNY"):
            return unit
        if unit.endswith("_per_share") and (pfx := unit.split("_", 1)[0].upper()) in ("USD", "HKD", "CNY"):
            return pfx
    return fallback_currency if fallback_currency in ("USD", "HKD", "CNY") else None


def _resolve_ef_per_share_currency(ef: dict[str, Any], ev: dict[str, Any], source_cache: SourceParseCache | None = None) -> str | None:
    if cur := _infer_currency_from_text(str(ef.get("currency") or "")):
        return cur
    fact_text = str(ev.get("fact") or "").strip()
    if not fact_text or ef.get("value") is None:
        return None
    try:
        ef_val = float(ef["value"])
    except (TypeError, ValueError):
        return None
    matched_curs: set[str] = set()
    found = False
    for sf in (source_cache.figures(fact_text) if source_cache is not None else extract_figures(fact_text)):
        if abs(sf.value - ef_val) <= 1e-6:
            found = True
            sf_cur = _resolve_per_share_currency(sf.unit, sf.currency)
            if not sf_cur:
                return None
            matched_curs.add(sf_cur)
    return next(iter(matched_curs)) if (found and len(matched_curs) == 1) else None


def _to_base(value: float, unit: str, scale: float = 1.0, currency: str | None = None) -> tuple[float, str]:
    mult, dim = UNIT_BASE.get(unit, (1.0, "other"))
    if dim == "per_share":
        cur = _resolve_per_share_currency(unit, currency)
        dim = f"{cur}_per_share" if cur else "unknown_per_share"
    if scale > 1.0 and mult in (1e6, 1e8, 1e9):
        return value * scale, dim
    return value * mult * scale, dim


def _are_dimensions_compatible(
    fig: ExtractedFigure, fig_base: float, fig_dim: str, src_unit: str, src_scale: float, src_base: float, src_dim: str
) -> bool:
    if fig_dim in ("unknown_currency", "unknown_per_share") or src_dim in ("unknown_currency", "unknown_per_share"):
        return False
    if fig_dim == src_dim:
        return True
    src_mult, fig_mult = UNIT_BASE.get(src_unit, (1.0, "other"))[0], UNIT_BASE.get(fig.unit, (1.0, "other"))[0]
    if fig_dim.endswith("_per_share") and src_dim in ("USD", "CNY", "HKD") and fig_dim == f"{src_dim}_per_share" and src_scale == 1.0 and src_mult == 1.0:
        return True
    if src_dim.endswith("_per_share") and fig_dim in ("USD", "CNY", "HKD") and src_dim == f"{fig_dim}_per_share" and fig.scale == 1.0 and fig_mult == 1.0:
        return True
    return fig_dim in ("count", "other") and src_dim in ("count", "other") and fig.scale == 1.0 and src_scale == 1.0 and fig_mult == 1.0 and src_mult == 1.0


def _figure_tol_base(fig: ExtractedFigure, fig_dim: str, src_dim: str | None = None) -> float:
    """Compute rounding tolerance in unified base units from ``fig``'s displayed precision."""
    ulp_half = 0.5 * (10.0 ** (-fig.decimals))
    is_pct = fig_dim == "pct" and (src_dim is None or src_dim == "pct")
    tol_display = (
        max(ulp_half, abs(fig.value) * 0.01)
        if (is_pct and fig.label_hint == "derived" and fig.value != 0)
        else ulp_half
    )
    fig_eff_scale = fig.scale if fig.scale > 1.0 else UNIT_BASE.get(fig.unit, (1.0, ""))[0]
    return tol_display * fig_eff_scale


def _within_tol(a: float, b: float, tol: float) -> bool:
    """``|a - b| <= tol`` plus float error that scales with magnitude, never a looser rounding rule."""
    return abs(a - b) <= tol + max(abs(a), abs(b)) * 4 * sys.float_info.epsilon


def values_within_tolerance(
    fig: ExtractedFigure, src_value: float, src_unit: str, src_scale: float = 1.0, *,
    stored_as_ratio: bool = False, pct_from_number_format: bool = False,
    src_currency: str | None = None, src_range: tuple[float, float] | None = None,
) -> tuple[bool, bool, float]:
    """Compare ``fig`` against ``(src_value, src_unit, src_scale)`` (or ``src_range``).

    Same-dimension magnitude differences (including 10x/100x/1000x transcription errors) return
    ``(False, False, diff)`` so they are classified as numerical conflicts rather than unit mismatches.
    """
    is_pct_ratio = stored_as_ratio or pct_from_number_format or bool(getattr(src_unit, "stored_as_ratio", False)) or bool(getattr(src_unit, "is_pct_number_format", False))
    eff_u: str = "pct" if is_pct_ratio else src_unit
    eff_s: float = 1.0 if is_pct_ratio else src_scale
    eff_c: str | None = None if is_pct_ratio else src_currency
    eff_v = src_value * 100.0 if is_pct_ratio else src_value
    fig_base, fig_dim = _to_base(fig.value, fig.unit, fig.scale, fig.currency)
    src_base, src_dim = _to_base(eff_v, eff_u, eff_s, eff_c)

    ulp_half = 0.5 * (10.0 ** (-fig.decimals))
    tol_base = _figure_tol_base(fig, fig_dim, src_dim)
    dims_compatible = _are_dimensions_compatible(fig, fig_base, fig_dim, eff_u, eff_s, src_base, src_dim)
    loc = fig.location or {}
    fig_lo, fig_hi = loc.get("range_low"), loc.get("range_high")
    if dims_compatible:
        if fig_lo is not None and fig_hi is not None:
            if src_range is not None:
                lo_b, hi_b = sorted((_to_base(float(fig_lo), fig.unit, fig.scale, fig.currency)[0], _to_base(float(fig_hi), fig.unit, fig.scale, fig.currency)[0]))
                rm = 100.0 if is_pct_ratio else 1.0
                s_lo_b, s_hi_b = sorted((_to_base(src_range[0] * rm, eff_u, eff_s, eff_c)[0], _to_base(src_range[1] * rm, eff_u, eff_s, eff_c)[0]))
                if (lo_b * s_lo_b < 0) or (hi_b * s_hi_b < 0):
                    return False, False, abs(fig_base - src_base)
                if _within_tol(lo_b, s_lo_b, tol_base) and _within_tol(hi_b, s_hi_b, tol_base):
                    return True, False, 0.0
            return False, False, abs(fig_base - src_base)
        if src_range is not None:
            return False, False, abs(fig_base - src_base)
        if fig_base * src_base < 0:
            return False, False, abs(fig_base - src_base)
        if _within_tol(fig_base, src_base, tol_base):
            return True, False, 0.0
        return False, False, abs(fig_base - src_base)

    if abs(fig.value - eff_v) <= ulp_half * 1.0001:
        return False, True, abs(fig_base - src_base)
    return False, False, abs(fig_base - src_base)


class SourceParseCache:
    """Parsed source bodies for one audit run."""

    def __init__(self) -> None:
        self._figures: dict[str, tuple[ExtractedFigure, ...]] = {}
        self._fig_index: dict[str, dict[str, tuple[list[float], list[ExtractedFigure]]]] = {}
        self._periods: dict[str, frozenset[str]] = {}
        self._tokens: dict[str, frozenset[str]] = {}
        self._aliases: dict[tuple[str, int], frozenset[str]] = {}
        self._merged_cells_key: tuple[int, int] | None = None
        self._merged_cells: dict[str, dict[str, Any]] | None = None
        self._cells_idx_key: tuple[int, int] | None = None
        self._cells_idx: dict[str, Any] | None = None

    def figures(self, body: str) -> tuple[ExtractedFigure, ...]:
        if (hit := self._figures.get(body)) is None:
            hit = self._figures[body] = tuple(extract_figures(body))
        return hit

    def figure_base_index(self, body: str) -> dict[str, tuple[list[float], list[ExtractedFigure]]]:
        if (hit := self._fig_index.get(body)) is None:
            by_dim: dict[str, list[tuple[float, int, ExtractedFigure]]] = {}
            for pos, sf in enumerate(self.figures(body)):
                if sf.exempt:
                    continue
                sb, sd = _to_base(sf.value, sf.unit, sf.scale, sf.currency)
                by_dim.setdefault(sd, []).append((sb, pos, sf))
            built: dict[str, tuple[list[float], list[ExtractedFigure]]] = {}
            for sd, rows in by_dim.items():
                rows.sort(key=lambda r: (r[0], r[1]))
                built[sd] = ([r[0] for r in rows], [r[2] for r in rows])
            hit = self._fig_index[body] = built
        return hit

    def has_value_match(self, body: str, fig: ExtractedFigure) -> bool:
        loc = fig.location or {}
        fig_lo, fig_hi = loc.get("range_low"), loc.get("range_high")
        fb, fd = _to_base(fig.value, fig.unit, fig.scale, fig.currency)
        if fd in ("unknown_currency", "unknown_per_share"):
            return False
        idx = self.figure_base_index(body)
        if not idx:
            return False
        cand_dims = [fd]
        if fd.endswith("_per_share") and fd[:-10] in ("USD", "CNY", "HKD"):
            cand_dims.append(fd[:-10])
        elif fd in ("USD", "CNY", "HKD"):
            cand_dims.append(f"{fd}_per_share")
        elif fd in ("count", "other"):
            cand_dims.append("other" if fd == "count" else "count")
        tol_base = _figure_tol_base(fig, fd) * 1.0002 + 1e-9
        if fig_lo is not None and fig_hi is not None:
            lo_b = _to_base(float(fig_lo), fig.unit, fig.scale, fig.currency)[0]
            hi_b = _to_base(float(fig_hi), fig.unit, fig.scale, fig.currency)[0]
            if lo_b > hi_b:
                lo_b, hi_b = hi_b, lo_b
            hit_lo = False
            hit_hi = False
            for sd in cand_dims:
                entry = idx.get(sd)
                if entry is None:
                    continue
                vals, sfs = entry
                for target_b, is_hi in ((lo_b, False), (hi_b, True), (fb, False)):
                    i = bisect.bisect_left(vals, target_b - tol_base)
                    n = len(vals)
                    while i < n and vals[i] <= target_b + tol_base:
                        sf = sfs[i]
                        sf_loc = sf.location or {}
                        sf_lo, sf_hi = sf_loc.get("range_low"), sf_loc.get("range_high")
                        if sf_lo is not None and sf_hi is not None:
                            if values_within_tolerance(fig, sf.value, sf.unit, sf.scale, src_currency=sf.currency, src_range=(float(sf_lo), float(sf_hi)))[0]:
                                return True
                        elif abs(vals[i] - lo_b) <= tol_base:
                            hit_lo = True
                        elif abs(vals[i] - hi_b) <= tol_base:
                            hit_hi = True
                        i += 1
                    if hit_lo and hit_hi:
                        return True
            return False
        lo_val, hi_val = fb - tol_base, fb + tol_base
        for sd in cand_dims:
            entry = idx.get(sd)
            if entry is None:
                continue
            vals, sfs = entry
            i = bisect.bisect_left(vals, lo_val)
            n = len(vals)
            while i < n and vals[i] <= hi_val:
                sf = sfs[i]
                if values_within_tolerance(fig, sf.value, sf.unit, sf.scale)[0]:
                    return True
                i += 1
        return False

    def periods(self, body: str) -> frozenset[str]:
        if (hit := self._periods.get(body)) is None:
            hit = self._periods[body] = frozenset(normalize_period(pm.group(1)) for pm in _PERIOD_TOKEN_RE.finditer(body)) - {""}
        return hit

    def recall_tokens(self, text: str) -> frozenset[str]:
        if (hit := self._tokens.get(text)) is None:
            hit = self._tokens[text] = frozenset(_extract_recall_tokens(text))
        return hit

    def alias_groups(self, text: str, aliases: dict[str, list[str]] | None = None) -> frozenset[str]:
        key = (text, id(aliases) if aliases else 0)
        if (hit := self._aliases.get(key)) is None:
            hit = self._aliases[key] = frozenset(_alias_groups_in_text(text, aliases))
        return hit

    def merged_model_cells(
        self, model_cells: dict[str, dict[str, Any]] | None, models_doc: dict[str, Any] | None
    ) -> dict[str, dict[str, Any]]:
        key = (id(model_cells), id(models_doc))
        if self._merged_cells is None or self._merged_cells_key != key:
            self._merged_cells = _merge_model_cells_with_models_doc(model_cells, models_doc)
            self._merged_cells_key = key
            self._cells_idx = None
            self._cells_idx_key = None
        return self._merged_cells

    def cells_index(
        self, cells_map: dict[str, dict[str, Any]], aliases: dict[str, list[str]] | None = None
    ) -> dict[str, Any]:
        """Precompute normalized cell entries and inverted token/alias/period/value indices once per run."""
        key = (id(cells_map), id(aliases) if aliases else 0)
        if self._cells_idx is not None and self._cells_idx_key == key:
            return self._cells_idx
        items: list[dict[str, Any]] = []
        by_spec: dict[str, int] = {}
        by_sheet: dict[tuple[str, str], list[int]] = {}
        by_token: dict[str, list[int]] = {}
        by_alias: dict[str, list[int]] = {}
        by_period: dict[str, list[int]] = {}
        by_dim_rows: dict[str, list[tuple[float, int]]] = {}
        seen_models: set[str] = set()
        for m_spec, c_info in cells_map.items():
            if not isinstance(c_info, dict) or c_info.get("sheet_ref") or c_info.get("error") or c_info.get("value") is None:
                continue
            norm_spec = _normalize_model_spec(m_spec)
            if norm_spec in seen_models:
                continue
            seen_models.add(norm_spec)
            try:
                f_val = float(c_info["value"])
            except (TypeError, ValueError):
                continue
            c_xp, c_sh, _c_coord = parse_model_spec(norm_spec)
            cu_obj = c_info.get("unit")
            cu: str = cu_obj if isinstance(cu_obj, str) and cu_obj else "other"
            c_cur = getattr(cu_obj, "currency", None) or c_info.get("currency")
            s_ratio = bool(
                c_info.get("stored_as_ratio")
                or c_info.get("pct_from_number_format")
                or getattr(cu_obj, "stored_as_ratio", False)
                or getattr(cu_obj, "is_pct_number_format", False)
            )
            c_text = _format_model_cell_text(norm_spec, c_info)
            src_toks = self.recall_tokens(c_text)
            src_aliases = self.alias_groups(c_text, aliases)
            c_period = normalize_period(c_info.get("period"))
            idx = len(items)
            items.append({
                "norm_spec": norm_spec,
                "c_info": c_info,
                "norm_xp": _normalize_vpath(c_xp),
                "sheet": c_sh,
                "value": f_val,
                "cu": cu,
                "c_cur": c_cur,
                "s_ratio": s_ratio,
                "c_text": c_text,
                "src_toks": src_toks,
                "src_aliases": src_aliases,
                "period": c_period,
            })
            by_spec[norm_spec] = idx
            if c_sh:
                by_sheet.setdefault((_normalize_vpath(c_xp), c_sh), []).append(idx)
            for tok in src_toks:
                by_token.setdefault(tok, []).append(idx)
            for al in src_aliases:
                by_alias.setdefault(al, []).append(idx)
            if c_period:
                by_period.setdefault(c_period, []).append(idx)
            eff_v = f_val * 100.0 if s_ratio else f_val
            eff_u = "pct" if s_ratio else cu
            eff_c = None if s_ratio else c_cur
            cb, cd = _to_base(eff_v, eff_u, 1.0, eff_c)
            by_dim_rows.setdefault(cd, []).append((cb, idx))
        by_dim_val: dict[str, tuple[list[float], list[int]]] = {}
        for cd, rows in by_dim_rows.items():
            rows.sort(key=lambda r: (r[0], r[1]))
            by_dim_val[cd] = ([r[0] for r in rows], [r[1] for r in rows])
        self._cells_idx = {
            "items": items,
            "by_spec": by_spec,
            "by_sheet": by_sheet,
            "by_token": by_token,
            "by_alias": by_alias,
            "by_period": by_period,
            "by_dim_val": by_dim_val,
        }
        self._cells_idx_key = key
        return self._cells_idx


def _dims_compatible_for_multiple(dim_a: str, dim_b: str) -> bool:
    if dim_a == dim_b and dim_a not in ("unknown_currency", "unknown_per_share", "pct", "x"):
        return True
    if any({dim_a, dim_b} == {c, f"{c}_per_share"} for c in ("USD", "CNY", "HKD", "TWD", "EUR", "GBP", "JPY")):
        return True
    return {dim_a, dim_b} <= {"count", "other"}


_CONCRETE_CURRENCIES = frozenset({"USD", "CNY", "HKD", "TWD", "EUR", "GBP", "JPY"})


def _base_currency_of_dim(dim: str) -> str | None:
    if dim in _CONCRETE_CURRENCIES:
        return dim
    if dim.endswith("_per_share") and dim[:-10] in _CONCRETE_CURRENCIES:
        return dim[:-10]
    return None


def verify_derived_formula(fig: ExtractedFigure, formula: str, op_a: ExtractedFigure, op_b: ExtractedFigure) -> tuple[bool, str]:
    """Pure arithmetic and unit-compatibility verification for a model-supplied derived formula and two operands."""
    f_kind = (formula or "").strip().lower()
    if f_kind not in ("ratio", "growth", "variance", "diff", "sum", "multiple", "bp_diff", "divide", "multiply"):
        return False, f"不支持的推算公式 {formula!r}"
    val_a, dim_a = _to_base(op_a.value, op_a.unit, op_a.scale, op_a.currency)
    val_b, dim_b = _to_base(op_b.value, op_b.unit, op_b.scale, op_b.currency)
    _fb, fd = _to_base(fig.value, fig.unit, fig.scale, fig.currency)
    same_amt = dim_a == dim_b and dim_a not in ("unknown_currency", "unknown_per_share", "pct", "x")
    if f_kind == "ratio" and fd != "pct" and _base_currency_of_dim(fd) is not None and fig.scale == 1.0:
        f_kind = "divide"
    if f_kind == "bp_diff":
        if dim_a != "pct" or dim_b != "pct" or fig.unit not in ("bp", "bps", "pct"):
            return False, "基点/百分点变动推算要求两个操作数均为百分比"
        return values_within_tolerance(fig, val_a - val_b, "pct")[0], f"({op_a.raw} - {op_b.raw}) = {val_a - val_b:+.2f}pp"
    if f_kind == "ratio":
        if not same_amt or val_b == 0:
            return False, "占比/比率推算要求两个同量纲非零数值"
        calc = (val_a / val_b) * 100.0
        return values_within_tolerance(fig, calc, "pct")[0], f"{op_a.raw} / {op_b.raw} = {calc:.2f}%"
    if f_kind == "divide":
        if val_b == 0:
            return False, "单价/人均推算要求分母非零"
        calc = val_a / val_b
        cur_a = _base_currency_of_dim(dim_a)
        if cur_a is not None and dim_b in ("count", "other"):
            return values_within_tolerance(fig, calc, cur_a, 1.0, src_currency=cur_a)[0], f"{op_a.raw} / {op_b.raw} = {calc:.2f} {cur_a}"
        if dim_a in ("count", "other") and dim_b in ("count", "other") and op_a.scale == op_b.scale:
            if _base_currency_of_dim(fd) is not None and fig.scale == 1.0:
                return values_within_tolerance(fig, calc, fig.unit, 1.0, src_currency=fig.currency)[0], f"{op_a.raw} / {op_b.raw} = {calc:.2f}"
            if fd in ("count", "other"):
                return values_within_tolerance(fig, calc, "other", 1.0)[0], f"{op_a.raw} / {op_b.raw} = {calc:.2f}"
        return False, "单价/人均推算要求分子为金额、分母为数量（或同量级无单位数值）"
    if f_kind == "multiply":
        cur_a, cur_b = _base_currency_of_dim(dim_a), _base_currency_of_dim(dim_b)
        calc = val_a * val_b
        if cur_a is not None and dim_b in ("count", "other"):
            return values_within_tolerance(fig, calc, cur_a, 1.0, src_currency=cur_a)[0], f"{op_a.raw} * {op_b.raw} = {calc:.2f} {cur_a}"
        if cur_b is not None and dim_a in ("count", "other"):
            return values_within_tolerance(fig, calc, cur_b, 1.0, src_currency=cur_b)[0], f"{op_a.raw} * {op_b.raw} = {calc:.2f} {cur_b}"
        if dim_a in ("count", "other") and dim_b in ("count", "other"):
            return values_within_tolerance(fig, calc, "other", 1.0)[0], f"{op_a.raw} * {op_b.raw} = {calc:.2f}"
        return False, "乘积推算要求金额/单价与数量相乘"
    if f_kind in ("growth", "variance"):
        if not same_amt or val_b == 0:
            return False, "增速/差异推算要求两个同量纲非零数值"
        calc = ((val_a - val_b) / abs(val_b)) * 100.0
        return values_within_tolerance(fig, calc, "pct")[0], f"({op_a.raw} - {op_b.raw}) / |{op_b.raw}| = {calc:+.2f}%"
    if f_kind in ("diff", "sum"):
        if not same_amt:
            return False, "加减推算要求两个同量纲数值"
        calc = (val_a - val_b) if f_kind == "diff" else (val_a + val_b)
        return values_within_tolerance(fig, calc, dim_a if dim_a in UNIT_BASE else op_a.unit, 1.0, src_currency=op_a.currency)[0], f"{op_a.raw} {'-' if f_kind == 'diff' else '+'} {op_b.raw}"
    if val_b == 0 or not _dims_compatible_for_multiple(dim_a, dim_b):
        return False, "倍数推算要求量纲兼容且分母非零"
    return values_within_tolerance(fig, val_a / val_b, "x")[0], f"{op_a.raw} / {op_b.raw} = {val_a / val_b:.2f}x"


# ---------------------------------------------------------------------------
# .xlsx XML cell reader (stdlib-only) with row/column headers & sheet unit note
# ---------------------------------------------------------------------------


def _parse_unit_from_label_text(text: str) -> str | None:
    s = (text or "").strip()
    if not s:
        return None
    low, currency = s.lower(), _infer_currency_from_text(s)
    if re.search(r"(?:美元/股|港元/股|港币/股|人民币/股|元/股|\$/sh(?:are)?\b|us\$/sh(?:are)?\b|hk\$/sh(?:are)?\b|(?:usd|hkd|cny|rmb)/sh(?:are)?\b|per\s+share\b|/sh(?:are)?\b|每股)", low):
        return _PerShareUnit("per_share", currency=currency)
    if m_canon := re.search(r"\b(usd|hkd|cny|rmb)_(100mn|bn|mn)\b", low):
        c_code = "CNY" if m_canon.group(1) == "rmb" else m_canon.group(1).upper()
        return f"{c_code}_{m_canon.group(2)}"
    if re.search(r"(?:\bbps\b|\bbp\b|基点)", low):
        return "bp"
    if low in ("%", "pct") or re.search(r"(?:[（\(\[【]\s*(?:%|pct)\s*[）\)\]】]|单位\s*[：:]\s*(?:%|pct\b))", low):
        return "pct"
    if low in ("x", "倍") or re.search(r"(?:[（\(\[【]\s*(?:x|倍)\s*[）\)\]】]|单位\s*[：:]\s*(?:x|倍))", low):
        return "x"
    mag = (
        "bn" if re.search(r"(?:十亿|\bbillions?\b|\bbn\b|(?:us\$|hk\$|\$|\busd|\bhkd|\bcny|\brmb)(?:[\s_]+in[\s_]+billions?|[\s_]*b\b)|\(\s*b\s*\))", low)
        else ("100mn" if re.search(r"(?<![十百千万])亿", low)
              else ("mn" if re.search(r"(?:百万|\bmillions?\b|\bmn\b|(?:us\$|hk\$|\$|\busd|\bhkd|\bcny|\brmb)(?:[\s_]+in[\s_]+millions?|[\s_]*m\b)|\(\s*m\s*\))", low) else None))
    )
    if currency and mag:
        return f"{currency}_{mag}"
    if mag:
        return f"unknown_{mag}"
    if currency and (
        low in ("$", "usd", "us$", "美元", "hk$", "hkd", "港元", "港币", "cny", "rmb", "人民币", "元", "¥", "￥")
        or re.search(r"(?:[（\(\[【]\s*(?:us\$|hk\$|\$|usd|hkd|cny|rmb|美元|港元|港币|人民币|元|[¥￥])\s*[）\)\]】]|单位\s*[：:]\s*(?:us\$|hk\$|\$|usd|hkd|cny|rmb|美元|港元|港币|人民币|元|[¥￥]))", low)
    ):
        return currency
    return None


def _parse_sheet_level_unit_note(text: str) -> str | None:
    s = (text or "").strip()
    if not s:
        return None
    if m := re.search(r"(?:单位|units?)\s*[：:]\s*(.+)", s, re.IGNORECASE):
        return _parse_unit_from_label_text(f"单位：{m.group(1).strip()}")
    if m_in := re.search(
        r"(?:(?:all\s+)?(?:figures|amounts|values|numbers)\s+in|\bin)\s+"
        r"((?:rmb|cny|usd|hkd|twd|eur|gbp|jpy|us\$|hk\$|\$|人民币|美元|港元|港币)[^,;\n）)]{0,32})",
        s,
        re.IGNORECASE,
    ):
        if u := _parse_unit_from_label_text(m_in.group(1).strip()):
            if not str(u).startswith("unknown_"):
                return u
    for m_par in re.finditer(r"[（(]([^）)]{3,48})[）)]", s):
        inner = m_par.group(1).strip()
        if re.search(
            r"(?:百万元?|亿元?|万元?|\bmillions?\b|\bbillions?\b|\bmn\b|\bbn\b|"
            r"\b(?:rmb|cny|usd|hkd)\s+[mb]\b)",
            inner,
            re.IGNORECASE,
        ):
            if u := _parse_unit_from_label_text(inner):
                if not str(u).startswith("unknown_"):
                    return u
    return None


def _is_pct_number_format(num_fmt: str) -> bool:
    fmt = (num_fmt or "").strip()
    return bool(fmt and fmt.lower() not in ("general", "@") and "%" in re.sub(r'"[^"]*"|\\.|_.|\*.', "", fmt))


def _parse_unit_from_number_format(num_fmt: str) -> str | None:
    fmt = (num_fmt or "").strip()
    if not fmt or fmt.lower() in ("general", "@"):
        return None
    if _is_pct_number_format(fmt):
        return _PctNumberFormatUnit("pct")
    low = fmt.lower()
    return "bp" if ("bps" in low or "bp" in low) else ("x" if ('"x"' in low or "'x'" in low or low.endswith("x")) else None)


_CELL_COORD_RE = re.compile(r"^([A-Z]{1,3})([1-9][0-9]*)$")
_BUILTIN_NUM_FMTS: dict[int, str] = {9: "0%", 10: "0.00%"}


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _find_child(elem: ET.Element, local_name: str) -> ET.Element | None:
    return next((ch for ch in elem if _local_tag(ch.tag) == local_name), None)


def _extract_rich_text(elem: ET.Element) -> str:
    parts: list[str] = []
    for ch in elem:
        ltag = _local_tag(ch.tag)
        if ltag == "t":
            parts.append(ch.text or "")
        elif ltag == "r":
            parts.extend(sub.text or "" for sub in ch if _local_tag(sub.tag) == "t")
    return "".join(parts)


def _normalize_cell_coord(cell: str) -> str:
    return re.sub(r"[\s$]+", "", (cell or "")).upper()


def parse_model_spec(m_spec: str) -> tuple[str, str, str]:
    """Parse ``<xlsx_path>[#!<Sheet>][!<Cell>]`` into ``(xlsx_path, sheet_name, cell_coord)``.

    Distinguishes cell references (``model.xlsx#B12`` or ``model.xlsx#Valuation Summary!C22``)
    from sheet-only references (``model.xlsx!Valuation`` or ``model.xlsx#Valuation Summary``).
    """
    s = (m_spec or "").strip()
    if "#" in s:
        path_part, rest = s.split("#", 1)
    elif "!" in s:
        path_part, rest = s.split("!", 1)
    else:
        return s, "", ""
    xlsx_path = path_part.strip()
    rest = rest.strip()
    if not rest:
        return xlsx_path, "", ""
    if "!" in rest:
        sh, coord = rest.split("!", 1)
        return xlsx_path, sh.strip().strip("'\""), _normalize_cell_coord(coord)
    norm_cand = _normalize_cell_coord(rest)
    if _split_cell_coord(norm_cand) is not None:
        return xlsx_path, "", norm_cand
    return xlsx_path, rest.strip().strip("'\""), ""


def _normalize_model_spec(m_spec: str) -> str:
    xlsx_path, sh, coord = parse_model_spec(m_spec)
    if not xlsx_path:
        return (m_spec or "").strip()
    if sh and coord:
        return f"{xlsx_path}#{sh}!{coord}"
    if coord:
        return f"{xlsx_path}#{coord}"
    if sh:
        return f"{xlsx_path}#{sh}"
    return xlsx_path


def _split_cell_coord(coord: str) -> tuple[int, int] | None:
    m = _CELL_COORD_RE.match(coord)
    if not m:
        return None
    col_idx = 0
    for ch in m.group(1):
        col_idx = col_idx * 26 + (ord(ch) - ord("A") + 1)
    return int(m.group(2)), col_idx


def _col_idx_to_letters(col_idx: int) -> str:
    out: list[str] = []
    n = col_idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(ord("A") + rem))
    return "".join(reversed(out))


def _resolve_workbook_sheets(zf: zipfile.ZipFile) -> list[tuple[str, str]]:
    namelist_set = set(zf.namelist())
    rel_map: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in namelist_set:
        for rel in ET.fromstring(zf.read("xl/_rels/workbook.xml.rels")):
            if _local_tag(rel.tag) != "Relationship":
                continue
            rid, target = (rel.attrib.get("Id") or "").strip(), (rel.attrib.get("Target") or "").strip()
            if not rid or not target:
                continue
            cand = posixpath.normpath(target.lstrip("/")) if target.startswith("/") else posixpath.normpath(posixpath.join("xl", target))
            rel_map[rid] = target.lstrip("/") if (cand not in namelist_set and target.lstrip("/") in namelist_set) else cand

    sheets: list[tuple[str, str]] = []
    if "xl/workbook.xml" in namelist_set:
        for elem in ET.fromstring(zf.read("xl/workbook.xml")).iter():
            if _local_tag(elem.tag) != "sheet":
                continue
            sname = (elem.attrib.get("name") or "").strip()
            rid = next((v.strip() for k, v in elem.attrib.items() if k.endswith("}id") or k == "r:id"), "")
            ws_path = rel_map.get(rid, "")
            if not ws_path and (sid := (elem.attrib.get("sheetId") or "").strip()):
                fb = f"xl/worksheets/sheet{sid}.xml"
                if fb in namelist_set:
                    ws_path = fb
            if sname and ws_path and ws_path in namelist_set:
                sheets.append((sname, ws_path))
    return sheets


def _load_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in set(zf.namelist()):
        return []
    return [_extract_rich_text(ch) for ch in ET.fromstring(zf.read("xl/sharedStrings.xml")) if _local_tag(ch.tag) == "si"]


def _load_style_num_formats(zf: zipfile.ZipFile) -> list[str]:
    if "xl/styles.xml" not in set(zf.namelist()):
        return []
    styles_root = ET.fromstring(zf.read("xl/styles.xml"))
    custom_fmts: dict[int, str] = {}
    if (nf_elem := _find_child(styles_root, "numFmts")) is not None:
        for nf in nf_elem:
            if _local_tag(nf.tag) == "numFmt":
                try:
                    custom_fmts[int(nf.attrib.get("numFmtId", "-1"))] = nf.attrib.get("formatCode", "")
                except ValueError:
                    pass
    xf_formats: list[str] = []
    if (xfs_elem := _find_child(styles_root, "cellXfs")) is not None:
        for xf in xfs_elem:
            if _local_tag(xf.tag) == "xf":
                try:
                    fid = int(xf.attrib.get("numFmtId", "0"))
                except ValueError:
                    fid = 0
                xf_formats.append(custom_fmts.get(fid) or _BUILTIN_NUM_FMTS.get(fid, ""))
    return xf_formats


def _parse_worksheet_cells(ws_xml_bytes: bytes) -> dict[str, ET.Element]:
    ws_root = ET.fromstring(ws_xml_bytes)
    cells: dict[str, ET.Element] = {}
    sheet_data = _find_child(ws_root, "sheetData")
    row_num = 0
    for row_elem in (sheet_data if sheet_data is not None else ws_root.iter()):
        if _local_tag(row_elem.tag) != "row":
            continue
        r_attr = (row_elem.attrib.get("r") or "").strip()
        row_num = int(r_attr) if r_attr.isdigit() else row_num + 1
        col_num = 0
        for c_elem in row_elem:
            if _local_tag(c_elem.tag) != "c":
                continue
            c_ref = _normalize_cell_coord(c_elem.attrib.get("r", ""))
            if (rc := _split_cell_coord(c_ref) if c_ref else None) is not None:
                row_num, col_num = rc
            else:
                col_num += 1
                c_ref = f"{_col_idx_to_letters(col_num)}{row_num}"
            cells[c_ref] = c_elem
    return cells


def _decode_cell_element(c_elem: ET.Element, shared_strings: list[str], loc: str) -> tuple[float | str | bool | None, str | None]:
    f_elem, v_elem, is_elem = _find_child(c_elem, "f"), _find_child(c_elem, "v"), _find_child(c_elem, "is")
    c_type = (c_elem.attrib.get("t") or "").strip()
    v_raw = (v_elem.text or "") if v_elem is not None else ""
    v_text = v_raw.strip()
    if f_elem is not None and c_type != "inlineStr" and (v_elem is None or (c_type != "str" and v_text == "")):
        return None, "公式没有缓存值（模型未重算，请先运行 recalc.py）"
    if c_type == "e":
        return None, f"模型单元格 {loc} 为错误值 ({v_text or 'error'})"
    if c_type == "s":
        if v_elem is None or not v_text:
            return None, f"模型单元格 {loc} 不存在或为空"
        try:
            idx = int(v_text)
        except ValueError:
            return None, f"模型单元格 {loc} 共享字符串索引无效 ({v_text!r})"
        return (shared_strings[idx], None) if 0 <= idx < len(shared_strings) else (None, f"模型单元格 {loc} 共享字符串索引越界 ({idx})")
    if c_type == "inlineStr":
        return (_extract_rich_text(is_elem), None) if is_elem is not None else ((v_raw, None) if v_elem is not None else (None, f"模型单元格 {loc} 不存在或为空"))
    if c_type == "str":
        return (v_raw, None) if v_elem is not None else (None, f"模型单元格 {loc} 不存在或为空")
    if c_type == "b":
        return (v_text in ("1", "true", "TRUE", "True"), None) if (v_elem is not None and v_text) else (None, f"模型单元格 {loc} 不存在或为空")
    if c_type in ("", "n"):
        if v_elem is None or not v_text:
            return None, f"模型单元格 {loc} 不存在或为空"
        try:
            return float(v_text), None
        except ValueError:
            return None, f"模型单元格 {loc} 数值解析失败 ({v_text!r})"
    return None, f"模型单元格 {loc} 类型未知 ({c_type!r})"


def _cell_stored_as_ratio(c_elem: ET.Element, xf_formats: list[str]) -> bool:
    s_attr = (c_elem.attrib.get("s") or "").strip()
    return s_attr.isdigit() and 0 <= int(s_attr) < len(xf_formats) and _is_pct_number_format(xf_formats[int(s_attr)])


class ModelCellReadResult(tuple):
    """Result of ``read_model_cell``: unpacks as ``(value, unit_hint, error)`` while carrying headers & ratio flags."""

    value: float | str | bool | None
    unit_hint: str | None
    error: str | None
    stored_as_ratio: bool
    unit_conflict_warning: str | None
    row_label: str
    col_label: str
    sheet_unit_note: str
    sheet_name: str

    def __new__(
        cls, value: float | str | bool | None, unit_hint: str | None, error: str | None, *,
        stored_as_ratio: bool = False, unit_conflict_warning: str | None = None,
        row_label: str = "", col_label: str = "", sheet_unit_note: str = "", sheet_name: str = "",
    ) -> ModelCellReadResult:
        obj = super().__new__(cls, (value, unit_hint, error))
        obj.value, obj.unit_hint, obj.error = value, unit_hint, error
        obj.stored_as_ratio, obj.unit_conflict_warning = bool(stored_as_ratio), unit_conflict_warning
        obj.row_label, obj.col_label, obj.sheet_unit_note, obj.sheet_name = row_label, col_label, sheet_unit_note, sheet_name
        return obj


def _infer_xml_cell_context(
    cells: dict[str, ET.Element], c_elem: ET.Element, coord: str, shared_strings: list[str], xf_formats: list[str]
) -> tuple[str | None, bool, str | None, str, str, str]:
    """Extract ``(unit_hint, stored_as_ratio, unit_conflict_warning, row_label, col_label, sheet_unit_note)``."""
    stored_as_ratio = _cell_stored_as_ratio(c_elem, xf_formats)
    label_unit: str | None = None
    row_labels: list[str] = []
    col_labels: list[str] = []
    sheet_unit_note = ""

    if (rc := _split_cell_coord(coord)) is not None:
        row_idx, col_idx = rc
        for c in range(1, min(col_idx, 4)):
            h_coord = f"{_col_idx_to_letters(c)}{row_idx}"
            if (h_elem := cells.get(h_coord)) is not None:
                h_val, h_err = _decode_cell_element(h_elem, shared_strings, h_coord)
                if h_err is None and isinstance(h_val, str) and h_val.strip():
                    row_labels.append(h_val.strip())
                    label_unit = label_unit or _parse_unit_from_label_text(h_val.strip())
        col_letters = _col_idx_to_letters(col_idx)
        for r in range(1, min(row_idx, 6)):
            h_coord = f"{col_letters}{r}"
            if (h_elem := cells.get(h_coord)) is not None:
                h_val, h_err = _decode_cell_element(h_elem, shared_strings, h_coord)
                if h_err is None and isinstance(h_val, str) and h_val.strip():
                    col_labels.append(h_val.strip())
                    label_unit = label_unit or _parse_unit_from_label_text(h_val.strip())
                elif h_err is None and isinstance(h_val, (int, float)) and not isinstance(h_val, bool):
                    iv = int(h_val)
                    if float(iv) == float(h_val) and 1900 <= iv <= 2100:
                        col_labels.append(str(iv))
        rows_with_numeric_data: set[int] = set()
        for k_coord, k_elem in cells.items():
            if (k_rc := _split_cell_coord(k_coord)) is not None and k_rc[0] < min(row_idx, 9):
                kv, ke = _decode_cell_element(k_elem, shared_strings, k_coord)
                if ke is None and isinstance(kv, (int, float)) and not isinstance(kv, bool):
                    if not (float(int(kv)) == float(kv) and 1900 <= int(kv) <= 2100):
                        rows_with_numeric_data.add(k_rc[0])
        for r in range(1, min(row_idx, 9)):
            for c in range(1, 7):
                h_coord = f"{_col_idx_to_letters(c)}{r}"
                if (h_elem := cells.get(h_coord)) is not None:
                    h_val, h_err = _decode_cell_element(h_elem, shared_strings, h_coord)
                    if h_err is None and isinstance(h_val, str) and h_val.strip():
                        # Only accept implicit parenthesized unit notes from title rows (no numeric data on the row)
                        is_explicit_note = bool(re.search(r"(?:单位|units?)\s*[：:]", h_val, re.IGNORECASE))
                        if r in rows_with_numeric_data and not is_explicit_note:
                            continue
                        if u := _parse_sheet_level_unit_note(h_val):
                            sheet_unit_note = sheet_unit_note or h_val.strip()
                            label_unit = label_unit or u
                            break
            if sheet_unit_note:
                break

    row_label, col_label = " / ".join(dict.fromkeys(row_labels)), " / ".join(dict.fromkeys(col_labels))
    if stored_as_ratio:
        warn = UNIT_FORMAT_CONFLICT_WARNING if (label_unit is not None and label_unit != "pct") else None
        return _PctNumberFormatUnit("pct"), True, warn, row_label, col_label, sheet_unit_note
    resolved_unit = label_unit
    if resolved_unit is None and (s_attr := (c_elem.attrib.get("s") or "").strip()).isdigit() and 0 <= int(s_attr) < len(xf_formats):
        resolved_unit = _parse_unit_from_number_format(xf_formats[int(s_attr)])
    return resolved_unit, False, None, row_label, col_label, sheet_unit_note


def _resolve_sheet_match(
    sheet_query: str, sheets: list[tuple[str, str]], *, drop_commentary: bool = False
) -> tuple[str, str] | None:
    """Resolve ``sheet_query`` against workbook sheets by exact, case-insensitive, or unique prefix match.

    ``drop_commentary`` (sheet-only references): when no sheet carries the full name, cut trailing
    commentary at a spaced separator (`#2024 年报 - 利润表汇总`), keeping the longest name that exists.
    """
    q = (sheet_query or "").strip().strip("'\"")
    if not q or not sheets:
        return None
    for sname, spath in sheets:
        if sname == q:
            return sname, spath
    q_low = q.lower()
    for sname, spath in sheets:
        if sname.lower() == q_low:
            return sname, spath
    pfx_matches = [(sname, spath) for sname, spath in sheets if sname.lower().startswith(q_low)]
    if len(pfx_matches) == 1:
        return pfx_matches[0]
    if drop_commentary:
        for sep in reversed(list(re.finditer(r"\s+[-–—:：]", q))):
            q_head = q[: sep.start()].strip()
            if q_head and (hit := _resolve_sheet_match(q_head, sheets)) is not None:
                return hit
    return None


def _infer_period_and_metric_from_headers(row_label: str, col_label: str) -> tuple[str, str]:
    inferred_period = ""
    for hdr_text in (col_label, row_label):
        if not hdr_text:
            continue
        pm = _PERIOD_TOKEN_RE.search(hdr_text)
        if pm:
            inferred_period = normalize_period(pm.group(1))
            break
        m_yr = re.search(r"\b((?:19|20)\d{2})\b", hdr_text)
        if m_yr:
            inferred_period = f"FY{m_yr.group(1)}"
            break
    inferred_metric = row_label or (col_label if not inferred_period else "")
    return inferred_period, inferred_metric


def _scan_worksheet_numeric_cells(
    ws_xml_bytes: bytes,
    resolved_sheet: str,
    shared_strings: list[str],
    xf_formats: list[str],
) -> list[dict[str, Any]]:
    """Scan all cached numeric cells and header metadata from one worksheet XML payload."""
    cells = _parse_worksheet_cells(ws_xml_bytes)

    row_labels_map: dict[int, tuple[str, str | None]] = {}
    col_labels_map: dict[int, tuple[str, str | None]] = {}
    sheet_unit_note = ""
    sheet_unit: str | None = None

    decoded_cache: dict[str, tuple[float | str | bool | None, str | None]] = {}

    def _dec(coord: str, elem: ET.Element) -> tuple[float | str | bool | None, str | None]:
        if coord not in decoded_cache:
            decoded_cache[coord] = _decode_cell_element(elem, shared_strings, f"{resolved_sheet}!{coord}")
        return decoded_cache[coord]

    coords_by_rc: list[tuple[int, int, str, ET.Element]] = []
    rows_present: set[int] = set()
    cols_present: set[int] = set()
    for coord, c_elem in cells.items():
        if (rc := _split_cell_coord(coord)) is not None:
            r_i, c_i = rc
            coords_by_rc.append((r_i, c_i, coord, c_elem))
            rows_present.add(r_i)
            cols_present.add(c_i)

    rows_with_numeric_data: set[int] = set()
    for r_i, _c_i, coord, c_elem in coords_by_rc:
        if r_i < 9:
            kv, ke = _dec(coord, c_elem)
            if ke is None and isinstance(kv, (int, float)) and not isinstance(kv, bool):
                if not (float(int(kv)) == float(kv) and 1900 <= int(kv) <= 2100):
                    rows_with_numeric_data.add(r_i)

    for r in range(1, 9):
        for c in range(1, 7):
            h_coord = f"{_col_idx_to_letters(c)}{r}"
            if (h_elem := cells.get(h_coord)) is not None:
                h_val, h_err = _dec(h_coord, h_elem)
                if h_err is None and isinstance(h_val, str) and h_val.strip():
                    is_explicit_note = bool(re.search(r"(?:单位|units?)\s*[：:]", h_val, re.IGNORECASE))
                    if r in rows_with_numeric_data and not is_explicit_note:
                        continue
                    if u := _parse_sheet_level_unit_note(h_val):
                        sheet_unit_note = h_val.strip()
                        sheet_unit = u
                        break
        if sheet_unit_note:
            break

    for r_i in rows_present:
        r_lbls: list[str] = []
        r_unit: str | None = None
        for c in range(1, 4):
            h_coord = f"{_col_idx_to_letters(c)}{r_i}"
            if (h_elem := cells.get(h_coord)) is not None:
                h_val, h_err = _dec(h_coord, h_elem)
                if h_err is None and isinstance(h_val, str) and h_val.strip():
                    r_lbls.append(h_val.strip())
                    r_unit = r_unit or _parse_unit_from_label_text(h_val.strip())
        row_labels_map[r_i] = (" / ".join(dict.fromkeys(r_lbls)), r_unit)

    for c_i in cols_present:
        c_lbls: list[str] = []
        c_unit: str | None = None
        c_letters = _col_idx_to_letters(c_i)
        for r in range(1, 7):
            h_coord = f"{c_letters}{r}"
            if (h_elem := cells.get(h_coord)) is not None:
                h_val, h_err = _dec(h_coord, h_elem)
                if h_err is None and isinstance(h_val, str) and h_val.strip():
                    c_lbls.append(h_val.strip())
                    c_unit = c_unit or _parse_unit_from_label_text(h_val.strip())
                elif h_err is None and isinstance(h_val, (int, float)) and not isinstance(h_val, bool):
                    iv = int(h_val)
                    if float(iv) == float(h_val) and 1900 <= iv <= 2100:
                        c_lbls.append(str(iv))
        col_labels_map[c_i] = (" / ".join(dict.fromkeys(c_lbls)), c_unit)

    out_cells: list[dict[str, Any]] = []
    coords_by_rc.sort(key=lambda t: (t[0], t[1]))
    for r_i, c_i, coord, c_elem in coords_by_rc:
        val, err = _dec(coord, c_elem)
        if err is not None or val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        if r_i <= 5 and float(int(val)) == float(val) and 1900 <= int(val) <= 2100:
            continue
        row_label, r_unit = row_labels_map.get(r_i, ("", None))
        col_label, c_unit = col_labels_map.get(c_i, ("", None))
        stored_as_ratio = _cell_stored_as_ratio(c_elem, xf_formats)
        label_unit = r_unit or c_unit or sheet_unit
        if stored_as_ratio:
            unit_hint: str | None = _PctNumberFormatUnit("pct")
            warn = UNIT_FORMAT_CONFLICT_WARNING if (label_unit is not None and label_unit != "pct") else None
        else:
            unit_hint = label_unit
            if unit_hint is None and (s_attr := (c_elem.attrib.get("s") or "").strip()).isdigit() and 0 <= int(s_attr) < len(xf_formats):
                unit_hint = _parse_unit_from_number_format(xf_formats[int(s_attr)])
            warn = None
        eff_unit: str = "pct" if stored_as_ratio else (unit_hint if unit_hint else "")
        cell_currency = None if stored_as_ratio else getattr(unit_hint, "currency", None)
        inferred_period, inferred_metric = _infer_period_and_metric_from_headers(row_label, col_label)
        out_cells.append({
            "coord": coord,
            "sheet_name": resolved_sheet,
            "value": float(val),
            "unit": eff_unit,
            "currency": cell_currency,
            "stored_as_ratio": stored_as_ratio,
            "pct_from_number_format": stored_as_ratio,
            "unit_conflict_warning": warn,
            "row_label": row_label,
            "col_label": col_label,
            "sheet_unit_note": sheet_unit_note,
            "period": inferred_period,
            "metric": inferred_metric,
        })
    return out_cells


def read_model_sheet_cells(raw_bytes: bytes, sheet: str) -> tuple[str, list[dict[str, Any]], str | None]:
    """Read all cached numeric cells and their row/col header metadata from one worksheet using stdlib only."""
    try:
        sheet_name = (sheet or "").strip().strip("'\"")
        if not sheet_name:
            return "", [], "模型工作表名为空"
        if not raw_bytes:
            return "", [], "模型文件为空"
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            sheets = _resolve_workbook_sheets(zf)
            if not sheets:
                return "", [], "模型文件中没有可用工作表"
            matched = _resolve_sheet_match(sheet_name, sheets, drop_commentary=True)
            if matched is None:
                return "", [], f"模型文件中没有工作表 {sheet_name}"
            resolved_sheet, target_ws_path = matched
            shared_strings, xf_formats = _load_shared_strings(zf), _load_style_num_formats(zf)
            out_cells = _scan_worksheet_numeric_cells(
                zf.read(target_ws_path), resolved_sheet, shared_strings, xf_formats
            )
            return resolved_sheet, out_cells, None
    except Exception as e:
        return "", [], f"模型工作表读取失败：{e}"


def read_workbook_all_sheets(
    raw_bytes: bytes, *, max_cells: int = 4000
) -> list[tuple[str, list[dict[str, Any]]]]:
    """Read cached numeric cells across all worksheets in a single ZipFile pass (bounded by ``max_cells``)."""
    if not raw_bytes:
        return []
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            sheets = _resolve_workbook_sheets(zf)
            if not sheets:
                return []
            shared_strings, xf_formats = _load_shared_strings(zf), _load_style_num_formats(zf)
            results: list[tuple[str, list[dict[str, Any]]]] = []
            total = 0
            for sname, ws_path in sheets:
                if total >= max_cells:
                    break
                scells = _scan_worksheet_numeric_cells(
                    zf.read(ws_path), sname, shared_strings, xf_formats
                )
                rem = max_cells - total
                if len(scells) > rem:
                    scells = scells[:rem]
                if scells:
                    results.append((sname, scells))
                    total += len(scells)
            return results
    except Exception:
        return []


def read_model_cell(raw_bytes: bytes, sheet: str, cell: str) -> ModelCellReadResult:
    """Read value, unit hint, row/col headers, sheet unit note, and error from an ``.xlsx`` cell using stdlib only."""
    try:
        sheet_name, cell_coord = (sheet or "").strip().strip("'\""), _normalize_cell_coord(cell)
        if not cell_coord or _split_cell_coord(cell_coord) is None:
            return ModelCellReadResult(None, None, f"模型单元格坐标无效 ({cell!r})")
        if not raw_bytes:
            return ModelCellReadResult(None, None, "模型文件为空")
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            sheets = _resolve_workbook_sheets(zf)
            target_ws_path, resolved_sheet = "", sheet_name
            if sheet_name:
                matched = _resolve_sheet_match(sheet_name, sheets)
                if matched is None:
                    return ModelCellReadResult(None, None, f"模型文件中没有工作表 {sheet_name}")
                resolved_sheet, target_ws_path = matched
            elif sheets:
                resolved_sheet, target_ws_path = sheets[0]
            else:
                return ModelCellReadResult(None, None, "模型文件中没有可用工作表")

            shared_strings, xf_formats = _load_shared_strings(zf), _load_style_num_formats(zf)
            cells = _parse_worksheet_cells(zf.read(target_ws_path))
            loc = f"{resolved_sheet}!{cell_coord}" if resolved_sheet else cell_coord
            if (c_elem := cells.get(cell_coord)) is None:
                return ModelCellReadResult(None, None, f"模型单元格 {loc} 不存在或为空", sheet_name=resolved_sheet)
            unit_hint, stored_as_ratio, warn, r_lbl, c_lbl, u_note = _infer_xml_cell_context(cells, c_elem, cell_coord, shared_strings, xf_formats)
            val, err = _decode_cell_element(c_elem, shared_strings, loc)
            return ModelCellReadResult(
                None if err is not None else val, unit_hint, err,
                stored_as_ratio=stored_as_ratio, unit_conflict_warning=warn,
                row_label=r_lbl, col_label=c_lbl, sheet_unit_note=u_note, sheet_name=resolved_sheet,
            )
    except Exception as e:
        return ModelCellReadResult(None, None, f"模型单元格读取失败：{e}")


def read_xlsx_cell(xlsx_bytes: bytes, sheet_and_cell: str) -> tuple[float | None, str | None]:
    spec = (sheet_and_cell or "").strip().lstrip("#")
    sheet_name, cell_coord = spec.split("!", 1) if "!" in spec else ("", spec)
    val, _, err = read_model_cell(xlsx_bytes, sheet_name, cell_coord)
    if err is not None:
        return None, err
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val), None
    return None, f"模型单元格 {spec} 非数值 ({val!r})"


def count_unrecalculated_formulas(raw_bytes: bytes) -> int:
    """Count formula cells lacking cached ``<v>`` across all worksheets."""
    if not raw_bytes:
        raise ValueError("模型文件为空")
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            ws_paths = [p for _, p in _resolve_workbook_sheets(zf)]
            ws_paths.extend(n for n in sorted(zf.namelist()) if n.startswith("xl/worksheets/") and n.endswith(".xml") and n not in ws_paths)
            if not ws_paths:
                raise ValueError("模型文件中没有可用工作表")
            missing = 0
            for ws_path in dict.fromkeys(ws_paths):
                for elem in ET.fromstring(zf.read(ws_path)).iter():
                    if _local_tag(elem.tag) != "c" or _find_child(elem, "f") is None:
                        continue
                    v_elem, is_elem, c_type = _find_child(elem, "v"), _find_child(elem, "is"), (elem.attrib.get("t") or "").strip()
                    has_cached = (v_elem is not None) if c_type == "str" else ((is_elem is not None or v_elem is not None) if c_type == "inlineStr" else bool((v_elem.text or "").strip() if v_elem is not None else ""))
                    if not has_cached:
                        missing += 1
            return missing
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"模型文件解析失败：{e}") from e


def _merge_model_cells_with_models_doc(
    model_cells: dict[str, dict[str, Any]] | None, models_doc: dict[str, Any] | None
) -> dict[str, dict[str, Any]]:
    cells_map: dict[str, dict[str, Any]] = {}
    file_errors: dict[str, dict[str, Any]] = {}
    for k, v in (model_cells or {}).items():
        if not isinstance(v, dict):
            continue
        ec = dict(v)
        s_ratio = bool(ec.get("stored_as_ratio") or ec.get("pct_from_number_format") or getattr(ec.get("unit"), "stored_as_ratio", False) or getattr(ec.get("unit"), "is_pct_number_format", False))
        if s_ratio:
            raw_u = str(ec.get("unit") or "").strip()
            if raw_u and raw_u.lower() not in ("pct", "%", "other", "none"):
                ec["unit_conflict_warning"] = ec.get("unit_conflict_warning") or UNIT_FORMAT_CONFLICT_WARNING
            ec.update({"unit": "pct", "stored_as_ratio": True, "pct_from_number_format": True})
        cells_map[k] = ec
        cells_map.setdefault(_normalize_model_spec(k), dict(ec))
        if v.get("from_xlsx") and v.get("error"):
            base_p = (k.split("#", 1)[0] if "#" in k else (k.split("!", 1)[0] if "!" in k else k)).strip()
            if base_p and (k == base_p or "读取失败" in str(v["error"]) or "为空" in str(v["error"])):
                file_errors[_normalize_vpath(base_p)] = dict(ec)

    for ver in (models_doc or {}).get("versions") or []:
        if not isinstance(ver, dict):
            continue
        vpath, recalc, ver_sha = str(ver.get("path") or "").strip(), ver.get("recalculated", True), str(ver.get("sha256") or "")
        file_err = file_errors.get(_normalize_vpath(vpath))
        for ko in ver.get("key_outputs") or []:
            if not isinstance(ko, dict) or not ko.get("cell"):
                continue
            cell_ref = str(ko["cell"]).strip()
            h_key, b_key = f"{vpath}#{cell_ref}", f"{vpath}!{cell_ref}"
            nh_key = _normalize_model_spec(h_key)
            ko_u_raw = str(ko.get("unit") or "").strip()
            ko_unit = ko_u_raw if ko_u_raw.lower() not in ("", "other", "none") else ""
            ko_period, ko_metric = normalize_period(ko.get("period")), str(ko.get("name") or "")
            existing = cells_map.get(h_key) or cells_map.get(b_key) or cells_map.get(nh_key) or (dict(file_err) if file_err else None)
            if existing is not None and existing.get("from_xlsx"):
                merged = dict(existing)
                s_ratio = bool(existing.get("stored_as_ratio") or existing.get("pct_from_number_format") or getattr(existing.get("unit"), "stored_as_ratio", False) or getattr(existing.get("unit"), "is_pct_number_format", False))
                merged.update({"stored_as_ratio": s_ratio, "pct_from_number_format": s_ratio, "recalculated": recalc})
                if s_ratio:
                    merged["unit"], merged["currency"] = "pct", None
                    if ko_unit and ko_unit.lower() not in ("pct", "%"):
                        merged["unit_conflict_warning"] = merged.get("unit_conflict_warning") or UNIT_FORMAT_CONFLICT_WARNING
                elif ko_unit == "per_share":
                    kc = _resolve_per_share_currency(existing.get("unit", ""), existing.get("currency")) or _infer_currency_from_text(ko_metric)
                    merged["unit"], merged["currency"] = _PerShareUnit("per_share", currency=kc), kc
                elif ko_unit:
                    merged["unit"] = ko_unit
                elif str(merged.get("unit") or "") == "per_share":
                    cc = _resolve_per_share_currency(existing.get("unit", ""), existing.get("currency"))
                    merged["unit"], merged["currency"] = _PerShareUnit("per_share", currency=cc), cc
                if ko_period and not merged.get("period"):
                    merged["period"] = ko_period
                if ko_metric and not merged.get("metric"):
                    merged["metric"] = ko_metric
                if ver_sha and not merged.get("sha256"):
                    merged["sha256"] = ver_sha
                cells_map[h_key] = cells_map[nh_key] = merged
                if b_key in cells_map:
                    cells_map[b_key] = merged
            elif existing is None and ko.get("value") is not None:
                eff_u: str = _PerShareUnit("per_share", currency=_infer_currency_from_text(ko_metric)) if ko_unit == "per_share" else ko_unit
                cells_map[h_key] = cells_map[nh_key] = {
                    "value": float(ko["value"]), "unit": eff_u, "stored_as_ratio": False, "pct_from_number_format": False,
                    "period": ko_period, "metric": ko_metric, "recalculated": recalc, "sha256": ver_sha,
                }
    return cells_map


# ---------------------------------------------------------------------------
# Unified citation target resolution (shared by pre-check and candidate recall)
# ---------------------------------------------------------------------------

_SCOPED_FACTS_TARGET_RE = re.compile(r"^(?:[\w./-]+[./])?facts\.md#", re.IGNORECASE)
_SHEET_MODEL_CELL_LIMIT = 12


@dataclasses.dataclass
class ResolvedCitationTargets:
    """Single source of truth for resolving a figure's explicit citations (pre-check + recall)."""

    evidence_ids: list[str] = dataclasses.field(default_factory=list)
    prov_ids: list[str] = dataclasses.field(default_factory=list)
    model_specs: list[str] = dataclasses.field(default_factory=list)
    model_sheets: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    facts_keys: list[str] = dataclasses.field(default_factory=list)
    broken_hints: list[str] = dataclasses.field(default_factory=list)
    broken_keys: list[str] = dataclasses.field(default_factory=list)
    uncertain_hints: list[str] = dataclasses.field(default_factory=list)
    hard_locked: bool = False
    has_structured_target: bool = False
    has_any_broken: bool = False

    @property
    def has_resolved_source(self) -> bool:
        return bool(
            self.evidence_ids
            or self.prov_ids
            or self.model_specs
            or self.model_sheets
            or self.facts_keys
        )


def _is_structured_citation_target(target: str) -> bool:
    t = (target or "").strip()
    return t.startswith(("evidence:", "model:", "prov:", "f:")) or bool(_SCOPED_FACTS_TARGET_RE.match(t))


def _broken(
    fig: ExtractedFigure,
    hint: str,
    keys: list[str] | None = None,
    *,
    allow_judge_fallback: bool = False,
) -> MatchOutcome:
    return MatchOutcome(
        figure=fig,
        matched=False,
        reason="unverified",
        hint=hint,
        lock_unverified=True,
        unverified_category="来源不可读",
        broken_ref_keys=list(keys or ()),
        allow_judge_fallback=allow_judge_fallback,
    )


def _source_read_uncertain(fig: ExtractedFigure, hint: str) -> MatchOutcome:
    return MatchOutcome(
        figure=fig,
        matched=False,
        reason="uncertain",
        hint=hint,
        lock_unverified=True,
        incomplete_reason="source_read_error",
    )


def resolve_provenance_target(
    pid: str, prov_map: dict[str, dict[str, Any]]
) -> tuple[str | None, dict[str, Any] | None]:
    """Resolve a ``prov:<pid>`` reference to a single canonical ``(full_pid, record)`` pair."""
    key = (pid or "").strip()
    if not key or not prov_map:
        return None, None
    if key in prov_map and isinstance(prov_map[key], dict):
        return key, prov_map[key]
    id_matches = [
        (k, v)
        for k, v in prov_map.items()
        if isinstance(v, dict)
        and (str(v.get("identifier") or "") == key or str(v.get("document_id") or "") == key)
    ]
    if len(id_matches) == 1:
        return id_matches[0]
    pfx_matches = [(k, v) for k, v in prov_map.items() if isinstance(v, dict) and k.startswith(key)]
    if len(pfx_matches) == 1:
        return pfx_matches[0]
    return None, None


def _match_sheet_in_cells_map(
    xlsx_path: str, sheet_query: str, cells_map: dict[str, dict[str, Any]]
) -> tuple[str, bool, str | None]:
    """Resolve a sheet-only ``model:<path>[#!<Sheet>]`` against ``cells_map``.

    Returns ``(resolved_sheet_name, is_recalculated_false, error_msg)``.
    """
    norm_xp = _normalize_vpath(xlsx_path)
    q = (sheet_query or "").strip().strip("'\"")
    if not norm_xp or not q:
        return "", False, None

    # 1. Explicit sheet_ref entry loaded from .xlsx
    for cand_k in (f"{xlsx_path}#{q}", f"{xlsx_path}!{q}", _normalize_model_spec(f"{xlsx_path}#{q}")):
        entry = cells_map.get(cand_k)
        if not isinstance(entry, dict):
            continue
        if entry.get("error"):
            return "", False, str(entry["error"])
        if entry.get("recalculated") is False:
            return "", True, None
        if entry.get("sheet_ref") and entry.get("sheet_name"):
            return str(entry["sheet_name"]), False, None

    # 2. Match against individual cells present in cells_map for this workbook
    available_sheets: dict[str, bool] = {}
    for k, ci in cells_map.items():
        if not isinstance(ci, dict) or ci.get("error") or ci.get("sheet_ref") or ci.get("value") is None:
            continue
        c_xp, c_sh, c_coord = parse_model_spec(k)
        if _normalize_vpath(c_xp) != norm_xp or not c_sh or not c_coord:
            continue
        recalc_ok = ci.get("recalculated") is not False
        available_sheets[c_sh] = available_sheets.get(c_sh, True) and recalc_ok
    if not available_sheets:
        # Check if workbook file itself failed to read
        file_err = cells_map.get(xlsx_path)
        if isinstance(file_err, dict) and file_err.get("error"):
            return "", False, str(file_err["error"])
        return "", False, None

    matched = _resolve_sheet_match(q, [(sh, sh) for sh in available_sheets], drop_commentary=True)
    if matched is None:
        return "", False, None
    resolved_sh = matched[0]
    if not available_sheets[resolved_sh]:
        return "", True, None
    return resolved_sh, False, None


def resolve_citation_targets(
    fig: ExtractedFigure,
    *,
    evidence_by_id: dict[str, dict[str, Any]],
    prov_map: dict[str, dict[str, Any]],
    facts_map: dict[str, dict[str, Any]],
    cells_map: dict[str, dict[str, Any]],
    draft_path: str = "",
    source_read_errors: dict[str, Any] | None = None,
) -> ResolvedCitationTargets:
    """Resolve all explicit citations of ``fig`` once so pre-check and recall share identical semantics."""
    res = ResolvedCitationTargets()

    def _add_unique(lst: list[Any], val: Any) -> None:
        if val not in lst:
            lst.append(val)

    def _record_broken(hint: str, keys: list[str] | None = None, *, hard_locked: bool = False) -> None:
        res.has_any_broken = True
        if hard_locked:
            res.hard_locked = True
        if hint:
            _add_unique(res.broken_hints, hint)
        for k in keys or ():
            if k:
                _add_unique(res.broken_keys, k)

    if fig.duplicate_citations:
        _record_broken(
            f"{'、'.join(fig.duplicate_citations)} 在引用表中重复定义",
            list(fig.duplicate_citations),
            hard_locked=True,
        )
    if fig.missing_citations:
        _record_broken(
            f"{'、'.join(fig.missing_citations)} 在引用表中没有对应项",
            list(fig.missing_citations),
            hard_locked=False,
        )

    raw_targets = list(fig.footnote_targets) if fig.footnote_targets else ([fig.footnote_target] if fig.footnote_target else [])
    targets: list[str] = []
    for rt in raw_targets:
        if not rt or not str(rt).strip():
            continue
        for part in str(rt).split(";"):
            p = part.strip()
            if p and p not in targets:
                targets.append(p)

    def _resolve_one(target_ref: str, *, _visited: set[str] | None = None, _scoped_path: str | None = None) -> bool:
        t = (target_ref or "").strip()
        if not t:
            return False
        if _is_structured_citation_target(t):
            res.has_structured_target = True

        if t.startswith("f:") or _SCOPED_FACTS_TARGET_RE.match(t):
            raw_ref = t[2:].strip() if t.startswith("f:") else t
            exp_path = _scoped_path
            if "#" in raw_ref:
                raw_p, fid = raw_ref.split("#", 1)
                fid = fid.strip()
                if raw_p.strip().startswith("/"):
                    _record_broken(f"脚注 {t} 用了绝对路径；facts 台账引用请写工作区相对路径", hard_locked=True)
                    return False
                norm_p = posixpath.normpath(raw_p.strip()).removeprefix("./")
                exp_path = norm_p if norm_p not in ("", ".") else "facts.md"
            else:
                fid = raw_ref
            lookup_key = f"{exp_path}#{fid}" if exp_path else fid
            visited = set(_visited or ())
            if lookup_key in visited:
                _record_broken(f"事实台账条目 {lookup_key} 存在循环引用（{t}）", hard_locked=True)
                return False
            visited.add(lookup_key)
            frow = facts_map.get(lookup_key) if exp_path else (facts_map.get(fid) if facts_map.get(fid) and not facts_map[fid].get("scoped_only") else None)
            if not frow:
                # Explicit scoped `<path>/facts.md#<key>` targets stay bound to that company's ledger file
                # (never silently falling back to another company's default ledger).
                _record_broken(
                    f"事实台账中没有条目 {lookup_key}，请检查引用的键名和对应的 facts.md 文件",
                    [f"f:{lookup_key}"],
                    hard_locked=bool(exp_path),
                )
                return False
            ref_str = str(frow.get("ref") or "").strip()
            if _is_structured_citation_target(ref_str):
                sub_parts = [sp.strip() for sp in ref_str.split(";") if sp.strip()]
                sub_ok = False
                for sp in sub_parts:
                    if _resolve_one(sp, _visited=visited, _scoped_path=exp_path):
                        sub_ok = True
                if sub_ok:
                    _add_unique(res.facts_keys, lookup_key)
                return sub_ok
            if frow.get("value") is None:
                _record_broken(f"事实台账条目 {lookup_key} 没有可用的数值", [f"f:{lookup_key}"])
                return False
            _add_unique(res.facts_keys, lookup_key)
            return True

        if t.startswith("evidence:"):
            eid = t.split(":", 1)[1].strip()
            ev = evidence_by_id.get(eid)
            if not ev:
                norm_eid = eid.replace("-", "").upper()
                for k_id, v_ev in evidence_by_id.items():
                    if k_id.replace("-", "").upper() == norm_eid:
                        ev, eid = v_ev, k_id
                        break
            if not ev:
                if (source_read_errors or {}).get("thesis"):
                    _add_unique(res.uncertain_hints, f"证据库（thesis）读取失败，无法确认 {t} — 交由 PM 决定")
                    return False
                _record_broken(f"Evidence {eid} not found in thesis.json", [f"evidence:{eid}"])
                return False
            if _is_legacy_thesis_evidence(ev):
                _record_broken("旧认知中的说法，尚未用原始来源核实", hard_locked=True)
                return False
            if _is_draft_self_ref(_extract_evidence_ref_path(ev), draft_path) and not (ev.get("figures") or []):
                _record_broken(f"证据 {eid} 的来源指向草稿自身，不能用于核实", hard_locked=True)
                return False
            _add_unique(res.evidence_ids, eid)
            return True

        if t.startswith("model:"):
            m_spec = t.split(":", 1)[1].strip()
            xlsx_path, sheet_name, cell_coord = parse_model_spec(m_spec)
            if cell_coord:
                norm_spec = _normalize_model_spec(m_spec)
                ci = (
                    cells_map.get(m_spec)
                    or cells_map.get(norm_spec)
                    or cells_map.get(m_spec.replace("!", "#", 1))
                    or cells_map.get(m_spec.replace("#", "!", 1))
                )
                if not ci:
                    _record_broken(f"Model cell {m_spec} not found", [f"model:{m_spec}"])
                    return False
                if ci.get("error"):
                    err_txt = str(ci["error"])
                    is_unrecalc = "公式没有缓存值" in err_txt or "未重算" in err_txt
                    _record_broken(
                        err_txt,
                        None if is_unrecalc else [f"model:{m_spec}"],
                        hard_locked=is_unrecalc,
                    )
                    return False
                if ci.get("recalculated") is False:
                    _record_broken(f"Model {m_spec} has recalculated=false in models.json; run recalc.py first", hard_locked=True)
                    return False
                if ci.get("value") is None:
                    _record_broken(f"Model cell {m_spec} has no numeric value", [f"model:{m_spec}"])
                    return False
                _add_unique(res.model_specs, norm_spec)
                return True
            if sheet_name:
                resolved_sh, recalc_false, sh_err = _match_sheet_in_cells_map(xlsx_path, sheet_name, cells_map)
                if recalc_false:
                    _record_broken(f"Model {m_spec} has recalculated=false in models.json; run recalc.py first", hard_locked=True)
                    return False
                if sh_err:
                    _record_broken(sh_err, [f"model:{m_spec}"])
                    return False
                if not resolved_sh:
                    _record_broken(f"Model sheet {m_spec} not found", [f"model:{m_spec}"])
                    return False
                _add_unique(res.model_sheets, (_normalize_vpath(xlsx_path), resolved_sh))
                return True
            _record_broken(f"Model cell {m_spec} not found", [f"model:{m_spec}"])
            return False

        if t.startswith("prov:"):
            pid = t.split(":", 1)[1].strip()
            r_pid, prec = resolve_provenance_target(pid, prov_map)
            if not prec or not r_pid:
                if (source_read_errors or {}).get("provenance"):
                    _add_unique(res.uncertain_hints, f"来源记录（provenance）读取失败，无法确认 {t} — 交由 PM 决定")
                    return False
                _record_broken(f"Provenance record {pid} not found", [f"prov:{pid}"])
                return False
            if _is_draft_provenance_record(prec, draft_path):
                _record_broken(f"来源记录 {pid} 指向草稿自身，不能用于核实", hard_locked=True)
                return False
            _add_unique(res.prov_ids, r_pid)
            return True

        return False

    for target in targets:
        _resolve_one(target)

    return res


def match_figures(
    figures: list[ExtractedFigure], *,
    thesis_doc: dict[str, Any] | None = None, models_doc: dict[str, Any] | None = None,
    model_cells: dict[str, dict[str, Any]] | None = None, provenance_records: dict[str, dict[str, Any]] | None = None,
    facts_ledger: dict[str, dict[str, Any]] | None = None, metric_aliases: dict[str, list[str]] | None = None,
    source_cache: SourceParseCache | None = None, evidence_ref_bodies: dict[str, str] | None = None,
    draft_path: str = "", deadline: float | None = None, pre_settled_by_id: dict[str, MatchOutcome] | None = None,
    source_read_errors: dict[str, Any] | None = None,
) -> list[MatchOutcome]:
    """Deterministic pre-check: mark structural blockquotes exempt and verify explicit citation keys exist and are readable."""
    evidence_by_id = {str(e["id"]): e for e in ((thesis_doc or {}).get("evidence") or []) if isinstance(e, dict) and "id" in e}
    prov_map, facts_map = provenance_records or {}, facts_ledger or {}
    cells_map = source_cache.merged_model_cells(model_cells, models_doc) if source_cache is not None else _merge_model_cells_with_models_doc(model_cells, models_doc)
    outcomes: list[MatchOutcome] = []

    for fig in figures:
        if fig.exempt:
            outcomes.append(MatchOutcome(figure=fig, matched=True, kind="exempt", ref=fig.exempt_reason))
            continue
        if pre_settled_by_id and fig.id in pre_settled_by_id:
            outcomes.append(dataclasses.replace(pre_settled_by_id[fig.id], figure=fig))
            continue
        if deadline is not None and time.monotonic() >= deadline:
            outcomes.append(MatchOutcome(figure=fig, matched=False, reason="uncertain", hint="核验未完成（截止时间已到）", lock_unverified=True, incomplete_reason="deadline"))
            continue
        targets = list(fig.footnote_targets) if fig.footnote_targets else ([fig.footnote_target] if fig.footnote_target else [])
        if not (targets or fig.missing_citations or fig.duplicate_citations):
            outcomes.append(MatchOutcome(figure=fig, matched=False, reason="unverified", hint="无引用，未在来源中找到", unverified_category="无脚注"))
            continue

        resolved = resolve_citation_targets(
            fig,
            evidence_by_id=evidence_by_id,
            prov_map=prov_map,
            facts_map=facts_map,
            cells_map=cells_map,
            draft_path=draft_path,
            source_read_errors=source_read_errors,
        )
        if resolved.broken_hints:
            outcomes.append(
                _broken(
                    fig,
                    "；".join(resolved.broken_hints),
                    resolved.broken_keys,
                    allow_judge_fallback=not resolved.hard_locked,
                )
            )
        elif resolved.uncertain_hints:
            outcomes.append(_source_read_uncertain(fig, "；".join(resolved.uncertain_hints)))
        else:
            outcomes.append(MatchOutcome(figure=fig, matched=False, reason="unverified", hint=f"来源里没有这一项（{targets[0]}）" if targets else "来源里没有这一项", unverified_category="来源里没有该项"))
    return outcomes


# ---------------------------------------------------------------------------
# Wide candidate recall for model-first judging
# ---------------------------------------------------------------------------


def _estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    return non_ascii + (len(text) - non_ascii + 3) // 4


_LEFT_CURRENCY_PREFIX_RE = re.compile(
    r"(?:(?:US|HK|RMB|CNY|USD|HKD|EUR|GBP|JPY)\s*\$?|[¥￥€£$]|人民币|美元|港元|港币)\s*$",
    re.IGNORECASE,
)
_RIGHT_UNIT_SUFFIX_RE = re.compile(
    r"^(?:\s?(?:%|％|bps|bp|pp|pts|per\s+share|/share|/sh|"
    r"(?:USD|HKD|CNY|RMB)_(?:100mn|bn|mn)|USD|HKD|CNY|RMB|"
    r"万亿元|千亿元|百亿元|亿元|千万元|百万元|万元|万亿|千亿|百亿|"
    r"亿港元|亿美元|百万美元|百万港元|百万|十亿|亿|万|千|"
    r"元/股|港元/股|港币/股|美元/股|人民币/股|元|港元|港币|美元|人民币|"
    r"个百分点|百分点|个基点|基点|倍|"
    r"billions?|millions?|thousands?|bn\b|mn\b|[BMKTbmkt](?![a-zA-Z])|[xX](?![a-zA-Z])))",
    re.IGNORECASE,
)


def _expand_span_to_preserve_numbers(body: str, start: int, end: int) -> tuple[int, int]:
    """Expand ``[start, end)`` outward so neither boundary cuts inside a numeric expression or its unit."""
    n = len(body)
    s = max(0, min(start, n))
    e = max(s, min(end, n))

    # Left boundary: if cutting inside/after a numeric token, sign, or currency prefix, walk left.
    if 0 < s < n:
        ch_at = body[s]
        ch_prev = body[s - 1]
        in_num = (
            (ch_at.isdigit() and (ch_prev.isdigit() or ch_prev in ".,_+-−($¥￥€£"))
            or (ch_at in ".,_%％" and ch_prev.isdigit())
            or (ch_prev.isdigit() and ch_at in "亿万千百元倍xXBMKTbmkt")
        )
        if in_num:
            limit_l = max(0, s - 48)
            while s > limit_l and (body[s - 1].isdigit() or body[s - 1] in ".,_"):
                s -= 1
            if s > limit_l and body[s - 1] in "+-−(":
                s -= 1
            prefix_slice = body[max(0, s - 16) : s]
            if m_cur := _LEFT_CURRENCY_PREFIX_RE.search(prefix_slice):
                s -= len(m_cur.group(0))

    # Right boundary: if cutting inside a numeric token or right before its unit/scale, walk right.
    if 0 < e < n:
        ch_prev = body[e - 1]
        ch_at = body[e]
        need_right = (
            ch_prev.isdigit()
            or (ch_prev in ".,_+-−$¥￥€£" and ch_at.isdigit())
            or (ch_prev in "亿万千百" and ch_at in "元港美币")
        )
        if need_right:
            limit_r = min(n, e + 48)
            while e < limit_r and (body[e].isdigit() or (body[e] in ".,_" and e + 1 < n and body[e + 1].isdigit())):
                e += 1
            if e < limit_r and body[e] == ")" and s < e and "(" in body[max(s, e - 24) : e]:
                e += 1
            if e < n:
                if m_u := _RIGHT_UNIT_SUFFIX_RE.match(body[e : min(n, e + 24)]):
                    e += len(m_u.group(0))

    return s, e


def split_text_into_chunks(
    body: str, *, max_tokens_per_chunk: int = 3500, overlap_chars: int = 120
) -> list[str]:
    """Split a long source text into overlapping chunks covering 100% of ``body`` within ``max_tokens_per_chunk``."""
    if not body:
        return []
    cap = max(100, int(max_tokens_per_chunk))
    if _estimate_text_tokens(body) <= cap:
        return [body]
    chunks: list[str] = []
    n = len(body)
    start = 0
    while start < n:
        tok_est = 0
        end = start
        while end < n:
            ch = body[end]
            tok_est += 4 if ord(ch) > 127 else 1
            if tok_est > cap * 4 and end > start:
                break
            end += 1
        if end < n:
            # Prefer a nearby sentence/newline boundary inside the last 15% of the chunk
            search_lo = start + max(1, int((end - start) * 0.85))
            for sep_idx in range(end - 1, search_lo - 1, -1):
                if body[sep_idx] in "\n。！？!?；;":
                    end = sep_idx + 1
                    break
        adj_s, adj_e = _expand_span_to_preserve_numbers(body, start, end)
        chunks.append(body[adj_s:adj_e])
        if adj_e >= n:
            break
        eff_overlap = min(overlap_chars, max(0, (adj_e - start) // 4))
        start = max(start + 1, adj_e - eff_overlap)
    return chunks


def _extract_hit_window_with_span(
    body: str, fig: ExtractedFigure, *, window: int = 1000, source_cache: SourceParseCache | None = None,
    q_tokens: set[str] | None = None, m_tokens: set[str] | None = None, has_val_hit: bool | None = None,
) -> tuple[str, tuple[int, int]]:
    if not body or len(body) <= window:
        return body, (0, len(body))
    hit_span: tuple[int, int] | None = None
    if fig.raw:
        if (wm := re.search(rf"(?<![0-9.+\-−]){re.escape(fig.raw)}(?![0-9.+\-−])", body)) is not None:
            hit_span = (wm.start(), wm.end())
    if hit_span is None and has_val_hit is not False:
        sfs = source_cache.figures(body) if source_cache is not None else extract_figures(body)
        line_starts, offset = [], 0
        for chunk in body.splitlines(keepends=True):
            line_starts.append(offset)
            offset += len(chunk)
        seen_on_line: dict[tuple[Any, str], int] = {}
        for sf in sfs:
            lno = (sf.location or {}).get("line")
            occ = seen_on_line.get((lno, sf.raw), 0)
            seen_on_line[(lno, sf.raw)] = occ + 1
            if sf.exempt or not sf.raw or not values_within_tolerance(fig, sf.value, sf.unit, sf.scale)[0]:
                continue
            pos = -1
            if isinstance(lno, int) and 1 <= lno <= len(line_starts):
                cursor = line_starts[lno - 1]
                for _ in range(occ + 1):
                    if (pos := body.find(sf.raw, cursor)) < 0:
                        break
                    cursor = pos + len(sf.raw)
            if pos < 0:
                pos = body.find(sf.raw)
            if pos >= 0:
                hit_span = (pos, pos + len(sf.raw))
                break
    low_body = body.lower()
    fp_low = normalize_period(fig.period).lower() if fig.period else ""
    # Prefer centering on a metric token near the figure's period so conflict sources show the target metric.
    if hit_span is None and m_tokens:
        for tok in sorted(m_tokens, key=len, reverse=True):
            if len(tok) < 2:
                continue
            if fp_low:
                cur = 0
                while (idx := low_body.find(tok, cur)) >= 0:
                    near = low_body[max(0, idx - window // 2) : min(len(body), idx + len(tok) + window // 2)]
                    if fp_low in near:
                        hit_span = (idx, idx + len(tok))
                        break
                    cur = idx + len(tok)
                if hit_span is not None:
                    break
            if (idx := low_body.find(tok)) >= 0:
                hit_span = (idx, idx + len(tok))
                break
    if hit_span is None and fp_low and (idx := low_body.find(fp_low)) >= 0:
        hit_span = (idx, idx + len(fp_low))
    if hit_span is None and q_tokens:
        for tok in sorted(q_tokens, key=len, reverse=True):
            if len(tok) >= 2 and (idx := low_body.find(tok)) >= 0:
                hit_span = (idx, idx + len(tok))
                break
    if hit_span is None:
        s, e = _expand_span_to_preserve_numbers(body, 0, min(len(body), window))
        return body[s:e], (s, e)
    start = max(0, (hit_span[0] + hit_span[1]) // 2 - window // 2)
    end = min(len(body), start + window)
    start = max(0, end - window)
    s, e = _expand_span_to_preserve_numbers(body, start, end)
    return body[s:e], (s, e)


_ISO_DATE_WIN_RE = re.compile(r"(?<![\d])((?:19|20)\d{2})[-/.](0?[1-9]|1[0-2])[-/.](0?[1-9]|[12]\d|3[01])(?![\d])")
_CN_DATE_WIN_RE = re.compile(r"((?:19|20)\d{2})\s*年\s*(0?[1-9]|1[0-2])\s*月\s*(0?[1-9]|[12]\d|3[01])\s*[日号]")


def _extract_dates_set(text: str) -> set[str]:
    out: set[str] = set()
    for m in _ISO_DATE_WIN_RE.finditer(text or ""):
        out.add(f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}")
    for m in _CN_DATE_WIN_RE.finditer(text or ""):
        out.add(f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}")
    return out


def _extract_semantic_window_with_span(
    body: str,
    fig: ExtractedFigure,
    *,
    window: int = 1000,
    local_tokens: set[str] | None = None,
    m_tokens: set[str] | None = None,
    local_aliases: set[str] | None = None,
    q_aliases: set[str] | None = None,
    metric_aliases: dict[str, list[str]] | None = None,
    exclude_span: tuple[int, int] | None = None,
    use_source_headings: bool = False,
) -> tuple[str, tuple[int, int]] | None:
    """Locate a semantic window centered on the draft's entity + metric + period outside ``exclude_span``.

    Prevents a same-value hit next to a DIFFERENT entity/period from hiding the paragraph that
    actually states the draft's entity/metric/period (e.g. a real conflict in a long cited doc).
    """
    if not body or len(body) <= window:
        return None
    loc_toks = {t for t in (local_tokens or set()) if len(t) >= 2}
    met_toks = {t for t in (m_tokens or set()) if len(t) >= 2}
    all_aliases = (local_aliases or set()) | (q_aliases or set())
    fig_p = normalize_period(fig.period)
    draft_sent = str((fig.location or {}).get("sentence") or "")
    draft_dates = _extract_dates_set(fig.period) | _extract_dates_set(draft_sent)
    if not (loc_toks or met_toks or all_aliases or fig_p or draft_dates):
        return None

    excl_toks = _extract_recall_tokens(body[exclude_span[0] : exclude_span[1]]) if exclude_span is not None else set()
    missing_loc_toks = (loc_toks - excl_toks) if exclude_span is not None else set()

    merged_aliases = {**DEFAULT_METRIC_ALIASES, **(metric_aliases or {})} if all_aliases else {}
    target_alias_words: list[tuple[str, list[str]]] = [
        (grp, [w.lower() for w in merged_aliases.get(grp, ())]) for grp in all_aliases if grp in merged_aliases
    ]

    # Split body into paragraph blocks; subdivide oversized blocks into line/half-window slices.
    blocks: list[tuple[int, int]] = []
    for pm in re.finditer(r"[^\n]+(?:\n(?!\s*\n)[^\n]+)*", body):
        bs, be = pm.start(), pm.end()
        if be - bs <= window:
            blocks.append((bs, be))
        else:
            for lm in re.finditer(r"[^\n]+", body[bs:be]):
                ls, le = bs + lm.start(), bs + lm.end()
                if le - ls <= window:
                    blocks.append((ls, le))
                else:
                    step = max(200, window // 2)
                    pos = ls
                    while pos < le:
                        blocks.append((pos, min(le, pos + window)))
                        pos += step

    # A block's subject may be named only in the heading above it (`## 甲公司` then `FY25 营收为 200 亿元`);
    # counted only when the draft's own subject comes from its heading.
    heading_starts: list[int] = []
    heading_texts: list[str] = []
    for hm in re.finditer(r"(?m)^#{1,6}[ \t]+[^\n]+", body) if use_source_headings else ():
        heading_starts.append(hm.start())
        heading_texts.append(hm.group(0))

    best_score: tuple[int, int, int, int, int, int] = (0, 0, 0, 0, 0, 0)
    best_block: tuple[int, int] | None = None
    for bs, be in blocks:
        if exclude_span is not None:
            ov = max(0, min(be, exclude_span[1]) - max(bs, exclude_span[0]))
            if ov > 0 and ov >= (be - bs) * 0.5:
                continue
        b_txt = body[bs:be]
        b_toks = _extract_recall_tokens(b_txt)
        if (h_i := bisect.bisect_right(heading_starts, bs) - 1) >= 0:
            b_toks = b_toks | _extract_recall_tokens(heading_texts[h_i])
        miss_hits = len(missing_loc_toks & b_toks) if missing_loc_toks else 0
        loc_hits = len(loc_toks & b_toks) if loc_toks else 0
        met_hits = len(met_toks & b_toks) if met_toks else 0
        al_hits = 0
        if target_alias_words:
            b_low = " ".join(b_txt.lower().split())
            al_hits = sum(1 for _grp, words in target_alias_words if any(_alias_in_metric(w, b_low) for w in words))
        per_hit = 0
        if fig_p:
            b_periods = {normalize_period(m.group(1)) for m in _PERIOD_TOKEN_RE.finditer(b_txt)}
            if fig_p in b_periods or fig_p.lower() in b_txt.lower():
                per_hit = 1
        if not per_hit and draft_dates:
            if draft_dates & _extract_dates_set(b_txt):
                per_hit = 1
        has_metric = bool(met_hits or al_hits)
        has_digit = bool(re.search(r"\d", b_txt))
        qualified = (
            (miss_hits > 0 and (has_metric or per_hit or has_digit))
            or (has_metric and per_hit and has_digit)
            or (loc_hits >= 2 and (has_metric or per_hit) and has_digit)
        )
        if not qualified:
            continue
        score = (miss_hits, int(has_metric and per_hit), per_hit, al_hits, loc_hits, met_hits)
        if score > best_score:
            best_score = score
            best_block = (bs, be)

    if best_block is None:
        return None
    center = (best_block[0] + best_block[1]) // 2
    start = max(0, center - window // 2)
    end = min(len(body), start + window)
    start = max(0, end - window)
    s, e = _expand_span_to_preserve_numbers(body, start, end)
    if exclude_span is not None:
        ov_win = max(0, min(e, exclude_span[1]) - max(s, exclude_span[0]))
        if ov_win >= (e - s) * 0.75:
            return None
    return body[s:e], (s, e)


def _extract_hit_window(
    body: str, fig: ExtractedFigure, *, window: int = 1000, source_cache: SourceParseCache | None = None,
    q_tokens: set[str] | None = None, m_tokens: set[str] | None = None, has_val_hit: bool | None = None,
) -> str:
    snip, _ = _extract_hit_window_with_span(
        body, fig, window=window, source_cache=source_cache, q_tokens=q_tokens, m_tokens=m_tokens, has_val_hit=has_val_hit
    )
    return snip


def _extract_local_recall_context(fig: ExtractedFigure) -> str:
    """Extract the tight phrase around ``fig`` (including entity head before enclosing parens) for entity/metric disambiguation."""
    loc = fig.location or {}
    if loc.get("table"):
        return " ".join(str(x or "") for x in (fig.metric, loc.get("row"), loc.get("col")) if x).strip()
    sent = str(loc.get("sentence") or "")
    if not sent:
        return str(fig.metric or "")
    cs, ce = loc.get("char_start"), loc.get("char_end")
    if not (isinstance(cs, int) and 0 <= cs < len(sent)):
        pos = sent.find(fig.raw) if fig.raw else -1
        if pos < 0:
            return f"{fig.metric} {sent}".strip()
        cs, ce = pos, pos + len(fig.raw)
    else:
        ce = ce if (isinstance(ce, int) and ce >= cs) else min(len(sent), cs + len(fig.raw))
    # Walk left across at most 90 chars; stop at hard clause separators outside parentheses.
    depth = 0
    left = max(0, cs - 90)
    idx = cs - 1
    while idx >= left:
        ch = sent[idx]
        if ch in "）)":
            depth += 1
        elif ch in "（(":
            if depth > 0:
                depth -= 1
            else:
                # We were inside parens like "Meta（毛利率 81.0%、OPM 37.8%、NTM P/E 17.3 倍）":
                # step past the entity/subject phrase immediately before the opening paren.
                e_idx = idx - 1
                e_limit = max(0, idx - 36)
                while e_idx >= e_limit and sent[e_idx] not in "。！？!?；;：:，,与和及|":
                    e_idx -= 1
                left = e_idx + 1
                break
        elif depth == 0 and ch in "。！？!?；;：:与|":
            left = idx + 1
            break
        idx -= 1
    right = min(len(sent), ce + 24)
    for r_idx in range(ce, right):
        if sent[r_idx] in "。！？!?；;）)":
            right = r_idx + 1
            break
    phrase = sent[left:right].strip()
    return f"{fig.metric} {phrase}".strip() if fig.metric else phrase


_SUBJECTLESS_RUN_RE = re.compile(
    r"同比|环比|增长|增加|下降|下滑|减少|提升|达到|实现|录得|约为|约|其中|全年|同期|上年|去年|本季度|季度|年度|截至|截止|"
    r"百万元|亿元|万元|美元|港元|人民币|元|亿|万|较|为|是|其|的|了|"
    r"non[-\s–—]*gaap|non[-\s–—]*ifrs|非\s*gaap|非\s*ifrs|gaap|ifrs|非通用会计准则|通用会计准则|经调整|调整后|口径"
)
_GENERIC_SUBJECT_RUNS = frozenset({"公司", "本公司", "该公司", "集团", "本集团"})
_NON_SUBJECT_LATIN = frozenset({"fy", "yoy", "qoq", "ttm", "ltm", "ntm", "bp", "bps", "pp", "usd", "rmb", "cny", "hkd", "mn", "bn"})


def _names_subject(local_text: str, fig: ExtractedFigure, metric_aliases: dict[str, list[str]] | None = None) -> bool:
    """Whether the draft phrase around ``fig`` names a subject beyond metric, period, number and filler words."""
    low = " ".join(re.sub(r"\[(?:\^|引用)[^\]]*\]", " ", local_text or "").lower().split())
    if fig.raw:
        low = low.replace(fig.raw.lower(), " ")
    low = _PERIOD_TOKEN_RE.sub(" ", low)
    merged = {**DEFAULT_METRIC_ALIASES, **(metric_aliases or {})}
    words = sorted({w.lower() for ws in merged.values() for w in ws if w}, key=len, reverse=True)
    for w in words:
        if w in low and _alias_in_metric(w, low):
            low = low.replace(w, " ")
    low = _SUBJECTLESS_RUN_RE.sub(" ", low)
    for run in re.findall(r"[a-z]{2,}|[\u4e00-\u9fff]{2,}", re.sub(r"[\d_]", " ", low)):
        if run not in _GENERIC_SUBJECT_RUNS and run not in _NON_SUBJECT_LATIN:
            return True
    return False


def _extract_recall_tokens(text: str) -> set[str]:
    low = (text or "").lower()
    if not low:
        return set()
    tokens = {m.group(0) for m in re.finditer(r"[a-z]{2,}[a-z0-9]*", low)}
    for m in re.finditer(r"[\u4e00-\u9fff]{2,}", low):
        chunk = m.group(0)
        tokens.add(chunk)
        tokens.update(chunk[k : k + 2] for k in range(len(chunk) - 1))
    return tokens


def _alias_groups_in_text(text: str, aliases: dict[str, list[str]] | None = None) -> set[str]:
    low = " ".join((text or "").lower().split())
    if not low:
        return set()
    merged = {**DEFAULT_METRIC_ALIASES, **(aliases or {})}
    return {grp for grp, words in merged.items() if any(_alias_in_metric(w.lower(), low) for w in words)}


def _format_model_cell_text(m_spec: str, c_info: dict[str, Any]) -> str:
    val, unit = c_info.get("value"), str(c_info.get("unit") or "")
    s_ratio = bool(c_info.get("stored_as_ratio") or c_info.get("pct_from_number_format"))
    val_disp = f"{float(val) * 100.0:.6g}% (raw {val})" if (s_ratio and isinstance(val, (int, float))) else f"{val} {unit}".strip()
    parts = [f"model:{m_spec}"]
    for k, lbl in (("row_label", "行头"), ("col_label", "列头"), ("sheet_unit_note", "表单位"), ("metric", "指标"), ("period", "期间")):
        if c_info.get(k):
            parts.append(f"{lbl}: {c_info[k]}")
    parts.append(f"数值: {val_disp}")
    return " | ".join(parts)


def _select_bounded_candidates(
    entries: list[tuple[tuple[int, ...], int, dict[str, Any]]],
    cap: int,
) -> list[dict[str, Any]]:
    """Select up to ``cap`` uncited/fallback candidates while preserving both same-metric conflict
    sources (different value) and value-matching sources."""
    relevant = [item for item in entries if any(item[0])]
    if len(relevant) <= cap:
        return [item[2] for item in relevant]

    selected = list(relevant[:cap])
    rest = relevant[cap:]
    if cap < 3 or not rest:
        return [item[2] for item in selected]

    def _ekey(it: tuple[Any, Any, dict[str, Any]]) -> tuple[str, str]:
        return (str(it[2].get("source_id") or ""), str(it[2].get("text") or ""))

    def _is_metric_conflict(key: tuple[int, ...]) -> bool:
        return bool(key[3] and key[5] and not key[6])  # metric_hit=1, dim_compat=1, not (val_hit or raw_hit)

    def _is_val_hit(key: tuple[int, ...]) -> bool:
        return bool(key[6])  # val_hit or raw_hit

    selected_keys = {_ekey(it) for it in selected}
    max_reserve = min(2, max(1, cap // 4))

    def _ensure_quota(pred: Any, protect_pred: Any) -> None:
        present = sum(1 for it in selected if pred(it[0]))
        if present >= max_reserve:
            return
        needed = max_reserve - present
        additions = [it for it in rest if pred(it[0]) and _ekey(it) not in selected_keys][:needed]
        for add_it in additions:
            # Replace the lowest-ranked item in `selected` that does not violate either quota.
            replace_idx = -1
            for pos in range(len(selected) - 1, -1, -1):
                k_pos = selected[pos][0]
                if pred(k_pos):
                    continue
                if protect_pred(k_pos) and sum(1 for it in selected if protect_pred(it[0])) <= max_reserve:
                    continue
                replace_idx = pos
                break
            if replace_idx < 0:
                break
            old_it = selected[replace_idx]
            selected_keys.discard(_ekey(old_it))
            selected[replace_idx] = add_it
            selected_keys.add(_ekey(add_it))

    # Guarantee same-metric conflict sources first, then numeric value hits, strictly within `cap`.
    _ensure_quota(_is_metric_conflict, _is_val_hit)
    _ensure_quota(_is_val_hit, _is_metric_conflict)
    selected.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in selected]


def retrieve_candidate_sources(
    fig: ExtractedFigure, *,
    thesis_doc: dict[str, Any] | None = None, models_doc: dict[str, Any] | None = None,
    model_cells: dict[str, dict[str, Any]] | None = None, provenance_records: dict[str, dict[str, Any]] | None = None,
    facts_ledger: dict[str, dict[str, Any]] | None = None, metric_aliases: dict[str, list[str]] | None = None,
    limit: int | None = None, source_cache: SourceParseCache | None = None,
    evidence_ref_bodies: dict[str, str] | None = None, draft_path: str = "",
) -> list[dict[str, Any]]:
    """Wide-recall candidate source snippets for model-first judging.

    - Uses ``resolve_citation_targets`` (the exact same resolver as ``match_figures``) so every
      resolvable cited source (evidence, model cell or sheet, provenance, and facts ledger) is
      consistently retained.
    - When all explicit citations resolve cleanly, recalls ONLY those cited sources (never
      truncated by ``limit``; sheet-only model citations recall the top relevant cells on that
      sheet).
    - When any citation is unreadable (non-hard-locked), keeps all resolvable cited sources and
      falls back to bounded uncited recall (tagged ``citation_fallback=True``) so broken citations
      still catch real conflicts and matches while the report still warns about invalid citations.
    - Uncited figures rank candidates by period + metric alignment first, then value match, then
      keyword overlap, and preserve same-metric different-value conflict sources within ``limit``.
    """
    cache = source_cache if source_cache is not None else SourceParseCache()
    evidence_by_id = {str(e["id"]): e for e in ((thesis_doc or {}).get("evidence") or []) if isinstance(e, dict) and "id" in e}
    prov_map, facts_map = provenance_records or {}, facts_ledger or {}
    cells_map = cache.merged_model_cells(model_cells, models_doc)

    resolved = resolve_citation_targets(
        fig,
        evidence_by_id=evidence_by_id,
        prov_map=prov_map,
        facts_map=facts_map,
        cells_map=cells_map,
        draft_path=draft_path,
    )
    if resolved.hard_locked:
        return []

    cited_ev_ids = set(resolved.evidence_ids)
    cited_prov_ids = set(resolved.prov_ids)
    cited_model_specs = set(resolved.model_specs)
    cited_model_sheets = set(resolved.model_sheets)
    cited_facts_keys = set(resolved.facts_keys)

    # Strict cited-only only when structured citations exist AND all of them resolved cleanly.
    cited_only = resolved.has_structured_target and resolved.has_resolved_source and not resolved.has_any_broken
    is_fallback_mode = resolved.has_any_broken
    # If all resolved citations are pure single-value scalars (`f:` facts or individual `model:` cells)
    # and NONE has a compatible dimension with `fig` (e.g. derived ratio `153.9%` citing `net_cash_basic` CNY_mn),
    # retain all cited scalars and supplement with bounded uncited recall so missing operands/conflicts are recalled.
    if (
        cited_only
        and not cited_ev_ids
        and not cited_prov_ids
        and not cited_model_sheets
        and (cited_model_specs or cited_facts_keys)
    ):
        fb, fd = _to_base(fig.value, fig.unit, fig.scale, fig.currency)
        any_scalar_compat = False
        any_unitless_scalar = False
        for ms in cited_model_specs:
            ci = cells_map.get(ms)
            if not isinstance(ci, dict) or ci.get("value") is None:
                continue
            cu_obj = ci.get("unit")
            cu_s = cu_obj if isinstance(cu_obj, str) and cu_obj else "other"
            c_cur_s = getattr(cu_obj, "currency", None) or ci.get("currency")
            sr_s = bool(
                ci.get("stored_as_ratio")
                or ci.get("pct_from_number_format")
                or getattr(cu_obj, "stored_as_ratio", False)
                or getattr(cu_obj, "is_pct_number_format", False)
            )
            if not sr_s and cu_s in ("", "other"):
                any_unitless_scalar = True
                break
            cb_s, cd_s = _to_base(
                float(ci["value"]) * 100.0 if sr_s else float(ci["value"]),
                "pct" if sr_s else cu_s,
                1.0,
                None if sr_s else c_cur_s,
            )
            if _are_dimensions_compatible(fig, fb, fd, "pct" if sr_s else cu_s, 1.0, cb_s, cd_s):
                any_scalar_compat = True
                break
        if not any_scalar_compat and not any_unitless_scalar:
            for fk in cited_facts_keys:
                frow = facts_map.get(fk)
                if not isinstance(frow, dict) or frow.get("value") is None:
                    continue
                fu_s = str(frow.get("unit") or "other")
                if fu_s in ("", "other"):
                    any_unitless_scalar = True
                    break
                fb_s, fd_s = _to_base(float(frow["value"]), fu_s, 1.0, frow.get("currency"))
                if _are_dimensions_compatible(fig, fb, fd, fu_s, 1.0, fb_s, fd_s):
                    any_scalar_compat = True
                    break
        if not any_scalar_compat and not any_unitless_scalar:
            cited_only = False
            is_fallback_mode = True

    fig_p = normalize_period(fig.period)
    loc = fig.location or {}
    m_text = " ".join(str(x or "") for x in (fig.metric, loc.get("row"), loc.get("col")))
    q_text = " ".join(str(x or "") for x in (fig.metric, loc.get("row"), loc.get("col"), loc.get("sentence")))
    local_text = _extract_local_recall_context(fig)
    m_tokens = _extract_recall_tokens(m_text)
    q_tokens, q_aliases = _extract_recall_tokens(q_text), _alias_groups_in_text(q_text, metric_aliases)
    local_tokens = _extract_recall_tokens(local_text) if local_text else set()
    local_aliases = _alias_groups_in_text(local_text, metric_aliases) if local_text else set()
    # When the draft sentence names no subject, the heading above it (`## 甲公司`) is the subject:
    # the semantic window then looks for the heading's tokens and scores source blocks by their headings.
    heading_is_subject = not loc.get("table") and not _names_subject(local_text, fig, metric_aliases)
    sem_local_tokens = (
        local_tokens | _extract_recall_tokens(str(loc.get("section") or "")) if heading_is_subject else local_tokens
    )

    # Sort key: (fn_hit, per_and_metric, pm_ctx_score, metric_hit, per_hit, val_or_raw, local_kw_ov, val_hit, raw_hit, kw_ov)
    # Within period+metric matches, local-clause entity/metric overlap (3x) + keyword overlap breaks ties ahead of
    # value match so true same-entity/same-period conflicts (e.g. Meta 15.7x vs Alphabet 17.3x) rank #1.
    cited_entries: list[tuple[tuple[int, ...], int, dict[str, Any]]] = []
    sheet_cell_entries: list[tuple[tuple[int, ...], int, dict[str, Any]]] = []
    uncited_entries: list[tuple[tuple[int, ...], int, dict[str, Any]]] = []
    seq = 0

    def _add(
        fn_hit: int,
        text: str,
        per_hit: int,
        val_hit: int,
        raw_hit: int,
        entry: dict[str, Any],
        *,
        is_sheet_cell: bool = False,
        dim_compat: int = 1,
        precomputed_toks: frozenset[str] | None = None,
        precomputed_aliases: frozenset[str] | None = None,
    ) -> None:
        nonlocal seq
        seq += 1
        src_toks = precomputed_toks if precomputed_toks is not None else (cache.recall_tokens(text) if text else frozenset())
        src_aliases = precomputed_aliases if precomputed_aliases is not None else (cache.alias_groups(text, metric_aliases) if text else frozenset())
        kw_ov = len(q_tokens & src_toks) if (q_tokens and src_toks) else 0
        local_kw_ov = len(local_tokens & src_toks) if (local_tokens and src_toks) else 0
        al_hit = int(bool(q_aliases & src_aliases)) if (q_aliases and src_aliases) else 0
        local_al_hit = int(bool(local_aliases & src_aliases)) if (local_aliases and src_aliases) else 0
        m_tok_hit = int(bool(m_tokens and src_toks and (m_tokens & src_toks)))
        metric_hit = 1 if (al_hit or local_al_hit or m_tok_hit) else 0
        per_and_metric = int(bool(per_hit and metric_hit))
        val_or_raw = int(bool(val_hit or raw_hit))
        if not fn_hit and is_fallback_mode:
            entry = {**entry, "citation_fallback": True}
        pm_ctx_score = (local_kw_ov * 3 + local_al_hit * 2 + dim_compat * 3 + kw_ov) if per_and_metric else 0
        key = (fn_hit, per_and_metric, pm_ctx_score, metric_hit, per_hit, dim_compat, val_or_raw, local_kw_ov, val_hit, raw_hit, kw_ov)
        if is_sheet_cell:
            sheet_cell_entries.append((key, -seq, entry))
        elif fn_hit:
            cited_entries.append((key, -seq, entry))
        else:
            uncited_entries.append((key, -seq, entry))

    def _text_vp(text: str) -> tuple[int, int]:
        if not text:
            return 0, 0
        p_hit = int(bool(fig_p and (fig_p in cache.periods(text) or fig_p.lower() in text.lower())))
        v_hit = int(cache.has_value_match(text, fig))
        return v_hit, p_hit

    # 1. thesis.json evidence[]
    for ev in (thesis_doc or {}).get("evidence") or []:
        if not isinstance(ev, dict) or "id" not in ev or _is_legacy_thesis_evidence(ev):
            continue
        eid = str(ev["id"])
        fn_hit = int(eid in cited_ev_ids)
        if cited_only and not fn_hit:
            continue
        fact_str = str(ev.get("fact") or "")
        val_hit, per_hit = _text_vp(fact_str)
        fig_lines: list[str] = []
        for ef in ev.get("figures") or []:
            if not isinstance(ef, dict):
                continue
            ef_u_raw = ef.get("unit") or "other"
            ef_u: str = ef_u_raw if isinstance(ef_u_raw, _PerShareUnit) else (_PerShareUnit("per_share", currency=_resolve_ef_per_share_currency(ef, ev, cache)) if str(ef_u_raw) == "per_share" else str(ef_u_raw))
            if ef.get("value") is not None:
                try:
                    if values_within_tolerance(fig, float(ef["value"]), ef_u)[0]:
                        val_hit = 1
                except (TypeError, ValueError):
                    pass
            if fig_p and normalize_period(ef.get("period")) == fig_p:
                per_hit = 1
            fig_lines.append(f"{ef.get('metric') or ''} ({ef.get('period') or ''}): {ef.get('value')} {ef.get('unit') or ''}")
        raw_hit = int(bool(fig.raw and fig.raw in fact_str))
        ref_path, ref_body = _resolve_evidence_ref_body(ev, evidence_ref_bodies, draft_path=draft_path)
        if _is_draft_self_ref(ref_path, draft_path) and not fig_lines:
            continue
        ev_identity = str((ev.get("source") or {}).get("identity") or "")
        base_combined = fact_str
        if fig_lines:
            base_combined = f"{base_combined} | Figures: {'; '.join(fig_lines)}".strip(" |")
        fact_has_hit = bool(val_hit or raw_hit)
        if ref_body:
            rv, rp = _text_vp(ref_body)
            val_hit, per_hit = max(val_hit, rv), max(per_hit, rp)
            raw_hit = max(raw_hit, int(bool(fig.raw and fig.raw in ref_body)))
            if fn_hit and len(ref_body) > 1000 and not (val_hit or raw_hit):
                ref_chunks = split_text_into_chunks(ref_body, max_tokens_per_chunk=3500, overlap_chars=120)
                for c_idx, chunk_txt in enumerate(ref_chunks):
                    prefix = f"{base_combined} | " if (c_idx == 0 and base_combined) else ""
                    chunk_tag = f" [{c_idx + 1}/{len(ref_chunks)}]" if len(ref_chunks) > 1 else ""
                    chunk_combined = f"{prefix}Ref({ref_path}){chunk_tag}: {chunk_txt}".strip(" |")
                    _add(fn_hit, chunk_combined, per_hit, val_hit, raw_hit, {
                        "source_id": eid, "ref": f"evidence:{eid}", "kind": "evidence",
                        "source_identity": ev_identity, "text": chunk_combined, "is_cited": True,
                        "source_truncated": False, "source_full_text": ref_body,
                        "source_base_text": base_combined, "fact_text": fact_str,
                    })
                continue
            win_len = (400 if fact_has_hit else 1000) if fn_hit else 500
            ref_snip, ref_span = _extract_hit_window_with_span(ref_body, fig, window=win_len, source_cache=cache, q_tokens=q_tokens, m_tokens=(m_tokens | local_tokens), has_val_hit=bool(rv))
            combined = f"{base_combined} | Ref({ref_path}): {ref_snip}".strip(" |")
            truncated = len(ref_body) > len(ref_snip)
            sem_win = _extract_semantic_window_with_span(
                ref_body,
                fig,
                window=1000 if fn_hit else 500,
                local_tokens=sem_local_tokens,
                m_tokens=m_tokens,
                use_source_headings=heading_is_subject,
                local_aliases=local_aliases,
                q_aliases=q_aliases,
                metric_aliases=metric_aliases,
                exclude_span=ref_span,
            )
            if sem_win is not None:
                sem_snip, sem_span = sem_win
                sem_combined = f"{base_combined} | Ref({ref_path}): {sem_snip}".strip(" |")
                sem_v, sem_p = _text_vp(sem_snip)
                sem_raw = int(bool(fig.raw and fig.raw in sem_snip))
                _add(fn_hit, sem_combined, max(per_hit, sem_p), sem_v, sem_raw, {
                    "source_id": eid, "ref": f"evidence:{eid}", "kind": "evidence",
                    "source_identity": ev_identity, "text": sem_combined, "is_cited": bool(fn_hit),
                    "source_truncated": len(ref_body) > len(sem_snip), "fact_text": fact_str,
                    "snippet_span": sem_span, "ref_path": ref_path,
                    "source_full_text": ref_body, "source_base_text": base_combined,
                })
        else:
            combined = base_combined
            ref_span = None
            truncated = False
        if combined:
            entry_ev: dict[str, Any] = {
                "source_id": eid, "ref": f"evidence:{eid}", "kind": "evidence",
                "source_identity": ev_identity, "text": combined, "is_cited": bool(fn_hit),
                "source_truncated": truncated, "fact_text": fact_str,
            }
            if ref_body and ref_span is not None:
                entry_ev["snippet_span"] = ref_span
                entry_ev["ref_path"] = ref_path
                entry_ev["source_full_text"] = ref_body
                entry_ev["source_base_text"] = base_combined
            _add(fn_hit, combined, per_hit, val_hit, raw_hit, entry_ev)

    # 1b. thesis.json market_view.figures[]
    if not cited_only and (mv_figs := (((thesis_doc or {}).get("market_view") or {}).get("figures") or [])):
        mv_lines, val_hit, per_hit = [], 0, 0
        for mvf in mv_figs:
            if not isinstance(mvf, dict) or mvf.get("value") is None:
                continue
            try:
                if values_within_tolerance(fig, float(mvf["value"]), str(mvf.get("unit") or "other"))[0]:
                    val_hit = 1
            except (TypeError, ValueError):
                pass
            if fig_p and normalize_period(mvf.get("period")) == fig_p:
                per_hit = 1
            mv_lines.append(f"{mvf.get('metric') or ''} ({mvf.get('period') or ''}): {mvf.get('value')} {mvf.get('unit') or ''}")
        if mv_lines:
            mv_text = "Market consensus figures: " + "; ".join(mv_lines)
            _add(0, mv_text, per_hit, val_hit, 0, {"source_id": "thesis:market_view", "ref": "thesis:market_view", "kind": "prov", "text": mv_text, "is_cited": False})

    # 2. models.json + model_cells (including sheet-only model citations & indexed workbook recall)
    if (not cited_only or cited_model_specs or cited_model_sheets) and cells_map:
        c_idx = cache.cells_index(cells_map, metric_aliases)
        c_items = c_idx["items"]
        if cited_only:
            cand_cell_indices: set[int] = set()
            for ms in cited_model_specs:
                if (pos := c_idx["by_spec"].get(ms)) is not None:
                    cand_cell_indices.add(pos)
            for sh_key in cited_model_sheets:
                cand_cell_indices.update(c_idx["by_sheet"].get(sh_key, ()))
        else:
            cand_cell_indices = set()
            for ms in cited_model_specs:
                if (pos := c_idx["by_spec"].get(ms)) is not None:
                    cand_cell_indices.add(pos)
            for sh_key in cited_model_sheets:
                cand_cell_indices.update(c_idx["by_sheet"].get(sh_key, ()))
            for tok in q_tokens:
                cand_cell_indices.update(c_idx["by_token"].get(tok, ()))
            for al in q_aliases:
                cand_cell_indices.update(c_idx["by_alias"].get(al, ()))
            if fig_p:
                cand_cell_indices.update(c_idx["by_period"].get(fig_p, ()))
            # Include numeric value hits via bisect on pre-indexed cells
            fb_c, fd_c = _to_base(fig.value, fig.unit, fig.scale, fig.currency)
            if fd_c not in ("unknown_currency", "unknown_per_share") and (loc.get("range_low") is None):
                cand_dims = [fd_c]
                if fd_c.endswith("_per_share") and fd_c[:-10] in ("USD", "CNY", "HKD"):
                    cand_dims.append(fd_c[:-10])
                elif fd_c in ("USD", "CNY", "HKD"):
                    cand_dims.append(f"{fd_c}_per_share")
                elif fd_c in ("count", "other"):
                    cand_dims.append("other" if fd_c == "count" else "count")
                tol_b = _figure_tol_base(fig, fd_c) * 1.0002 + 1e-9
                for cd_i in cand_dims:
                    if (dv_entry := c_idx["by_dim_val"].get(cd_i)) is not None:
                        dv_vals, dv_idxs = dv_entry
                        bi = bisect.bisect_left(dv_vals, fb_c - tol_b)
                        while bi < len(dv_vals) and dv_vals[bi] <= fb_c + tol_b:
                            cand_cell_indices.add(dv_idxs[bi])
                            bi += 1
        fb_fig_m, fd_fig_m = _to_base(fig.value, fig.unit, fig.scale, fig.currency)
        for pos in sorted(cand_cell_indices):
            ci_rec = c_items[pos]
            norm_spec = ci_rec["norm_spec"]
            c_info = ci_rec["c_info"]
            exact_cell_hit = norm_spec in cited_model_specs
            sheet_cell_hit = bool(cited_model_sheets and (ci_rec["norm_xp"], ci_rec["sheet"]) in cited_model_sheets)
            fn_hit = int(exact_cell_hit or sheet_cell_hit)
            if cited_only and not fn_hit:
                continue
            cu = ci_rec["cu"]
            c_cur = ci_rec["c_cur"]
            s_ratio = ci_rec["s_ratio"]
            val_hit = int(
                values_within_tolerance(
                    fig, ci_rec["value"], cu, stored_as_ratio=s_ratio, src_currency=None if s_ratio else c_cur
                )[0]
            )
            eff_cu = "pct" if s_ratio else cu
            eff_cv = ci_rec["value"] * 100.0 if s_ratio else ci_rec["value"]
            cb_m, cd_m = _to_base(eff_cv, eff_cu, 1.0, None if s_ratio else c_cur)
            cell_dim_compat = int(
                eff_cu in ("", "other")
                or _are_dimensions_compatible(fig, fb_fig_m, fd_fig_m, eff_cu, 1.0, cb_m, cd_m)
            )
            c_text = ci_rec["c_text"]
            c_per_hit = int(
                bool(
                    fig_p
                    and (
                        ci_rec["period"] == fig_p
                        or (
                            fig_p == "NTM"
                            and bool(re.search(r"(?<![a-z])(?:fwd|forward|ntm)(?![a-z])", c_text, re.IGNORECASE))
                        )
                    )
                )
            )
            _add(
                fn_hit,
                c_text,
                c_per_hit,
                val_hit,
                0,
                {
                    "source_id": norm_spec, "ref": f"model:{norm_spec}", "kind": "model", "text": c_text,
                    "cell_value": ci_rec["value"], "cell_unit": "pct" if s_ratio else cu,
                    "cell_currency": None if s_ratio else c_cur, "stored_as_ratio": s_ratio,
                    "period": ci_rec["period"], "raw_period": str(c_info.get("period") or ""),
                    "row_label": str(c_info.get("row_label") or ""), "col_label": str(c_info.get("col_label") or ""),
                    "metric": str(c_info.get("metric") or c_info.get("row_label") or ""),
                    "source_sha256": str(c_info.get("sha256") or ""), "is_cited": bool(fn_hit),
                    **({"from_sheet_ref": True} if (sheet_cell_hit and not exact_cell_hit) else {}),
                },
                is_sheet_cell=(sheet_cell_hit and not exact_cell_hit),
                dim_compat=cell_dim_compat,
                precomputed_toks=ci_rec["src_toks"],
                precomputed_aliases=ci_rec["src_aliases"],
            )

    # 3. provenance_records
    prov_iter = (
        ((pid, prov_map[pid]) for pid in cited_prov_ids if pid in prov_map)
        if cited_only
        else prov_map.items()
    )
    for pid, prec in prov_iter:
        if not isinstance(prec, dict) or _is_draft_provenance_record(prec, draft_path):
            continue
        body = str(prec.get("body") or prec.get("body_inline") or prec.get("result_snippet") or "")
        if not body:
            continue
        val_hit, per_hit = _text_vp(body)
        raw_hit = int(bool(fig.raw and fig.raw in body))
        fn_hit = int(pid in cited_prov_ids)
        sha = str(prec.get("result_sha256") or "")
        if fn_hit and len(body) > 1000 and not (val_hit or raw_hit):
            for chunk_txt in split_text_into_chunks(body, max_tokens_per_chunk=3500, overlap_chars=120):
                _add(fn_hit, chunk_txt, per_hit, val_hit, raw_hit, {
                    "source_id": pid, "ref": f"prov:{pid}", "kind": "prov", "text": chunk_txt,
                    "source_sha256": sha, "is_cited": True, "source_truncated": False,
                    "source_full_text": body,
                })
        else:
            if not fn_hit and limit is not None and not (val_hit or raw_hit or per_hit):
                if (not q_tokens or not (q_tokens & cache.recall_tokens(body))) and (
                    not q_aliases or not (q_aliases & cache.alias_groups(body, metric_aliases))
                ):
                    continue
            p_win_len = 1000 if fn_hit else 500
            p_text, p_span = _extract_hit_window_with_span(body, fig, window=p_win_len, source_cache=cache, q_tokens=q_tokens, m_tokens=(m_tokens | local_tokens), has_val_hit=bool(val_hit))
            truncated = len(body) > len(p_text)
            entry_p: dict[str, Any] = {
                "source_id": pid, "ref": f"prov:{pid}", "kind": "prov", "text": p_text,
                "source_sha256": sha, "is_cited": bool(fn_hit), "source_truncated": truncated,
            }
            if truncated:
                entry_p["source_full_text"] = body
                entry_p["snippet_span"] = p_span
            _add(fn_hit, p_text, per_hit, val_hit, raw_hit, entry_p)
            if truncated:
                p_sem = _extract_semantic_window_with_span(
                    body,
                    fig,
                    window=p_win_len,
                    local_tokens=sem_local_tokens,
                    m_tokens=m_tokens,
                    use_source_headings=heading_is_subject,
                    local_aliases=local_aliases,
                    q_aliases=q_aliases,
                    metric_aliases=metric_aliases,
                    exclude_span=p_span,
                )
                if p_sem is not None:
                    p_sem_txt, p_sem_span = p_sem
                    sv, sp = _text_vp(p_sem_txt)
                    sr = int(bool(fig.raw and fig.raw in p_sem_txt))
                    _add(fn_hit, p_sem_txt, sp, sv, sr, {
                        "source_id": pid, "ref": f"prov:{pid}", "kind": "prov", "text": p_sem_txt,
                        "source_sha256": sha, "is_cited": bool(fn_hit), "source_truncated": len(body) > len(p_sem_txt),
                        "source_full_text": body, "snippet_span": p_sem_span,
                    })

    # 4. facts_ledger (uses exact resolved keys from `resolve_citation_targets`)
    if not cited_only or cited_facts_keys:
        for fid, frow in facts_map.items():
            if not isinstance(frow, dict):
                continue
            fn_hit = int(fid in cited_facts_keys)
            if cited_only and not fn_hit:
                continue
            if (frow.get("scoped_only") or "#" in fid) and not fn_hit:
                continue
            fp, fu = normalize_period(frow.get("period")), str(frow.get("unit") or "other")
            val_hit = 0
            if frow.get("value") is not None:
                try:
                    val_hit = int(values_within_tolerance(fig, float(frow["value"]), fu, src_currency=frow.get("currency"))[0])
                except (TypeError, ValueError):
                    pass
            f_text = f"{frow.get('metric') or ''} ({fp}): {frow.get('value')} {frow.get('unit') or ''} (ref={frow.get('ref') or ''})"
            _add(
                fn_hit,
                f_text,
                int(bool(fig_p and fp == fig_p)),
                val_hit,
                0,
                {
                    "source_id": fid, "ref": f"f:{fid}", "kind": "facts", "text": f_text,
                    "is_cited": bool(fn_hit), "period": fp, "metric": str(frow.get("metric") or ""),
                    "fact_value": frow.get("value"), "fact_unit": fu, "fact_currency": frow.get("currency"),
                },
            )

    cited_entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    sheet_cell_entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    uncited_entries.sort(key=lambda item: (item[0], item[1]), reverse=True)

    result_list: list[dict[str, Any]] = [item[2] for item in cited_entries]
    if sheet_cell_entries:
        # For sheet-only model citations, recall the top relevant cells on the sheet (preserving both
        # same-metric conflict cells and value-matching cells); fall back to first cells if none matched signals.
        sheet_selected = _select_bounded_candidates(
            [((0, *it[0][1:]), it[1], it[2]) for it in sheet_cell_entries],
            cap=_SHEET_MODEL_CELL_LIMIT,
        )
        if not sheet_selected:
            sheet_selected = [it[2] for it in sheet_cell_entries[:_SHEET_MODEL_CELL_LIMIT]]
        result_list.extend(sheet_selected)

    if cited_only:
        return result_list
    if limit is None:
        result_list.extend(item[2] for item in uncited_entries)
        return result_list

    result_list.extend(_select_bounded_candidates(uncited_entries, cap=max(1, int(limit))))
    return result_list
