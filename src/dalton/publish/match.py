"""Citation existence checks, unit/formula math, `.xlsx` cell reading, and wide candidate recall (PK.9)."""

from __future__ import annotations

import bisect
import dataclasses
import io
import posixpath
import re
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
DEFAULT_METRIC_ALIASES: dict[str, list[str]] = {
    "revenue": ["revenue", "revenues", "total revenue", "sales", "营收", "总营收", "收入", "营业收入", "总收入", "销售额"],
    "subscription_revenue": ["subscription revenue", "订阅收入", "订阅营收"],
    "arr": ["arr", "annual recurring revenue", "net new arr", "年度经常性收入", "净新增arr", "期末arr"],
    "ad_revenue": ["ad revenue", "advertising revenue", "广告收入", "广告营收"],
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
    "fcf": ["fcf", "free cash flow", "自由现金流", "经营现金流", "operating cash flow"],
    "cash_debt": ["cash", "cash and cash equivalents", "net cash", "total debt", "现金", "净现金", "货币资金", "有息负债", "总负债"],
    "dap": ["dap", "dau", "mau", "family dap", "日活", "月活", "日活跃用户", "月活跃用户"],
    "retention": ["nrr", "ndr", "net retention", "dollar-based net retention", "gross retention", "留存率", "净留存", "续费率"],
    "gmv": ["gmv", "gross merchandise volume", "交易总额", "电商gmv"],
    "backlog": ["backlog", "rpo", "remaining performance obligation", "在手订单", "新增订单", "订单"],
    "pe": ["p/e", "pe", "市盈率", "估值倍数"],
    "ps_pb_ev": ["p/s", "ps", "p/b", "pb", "ev/ebitda", "ev/sales", "ev/revenue", "市销率", "市净率", "企业价值倍数"],
    "roe_roic": ["roe", "roic", "roa", "净资产收益率", "投入资本回报率"],
    "dividend": ["dividend", "dividend yield", "payout ratio", "股息", "股息率", "分红", "派息率", "每股股息"],
    "shares": ["shares", "diluted shares", "total shares", "总股本", "股本", "流通股"],
    "target_price": ["target price", "tp", "目标价", "收盘价", "基准价", "股价"],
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
    if re.search(r"(?:人民币|亿元|百万元|万元|元/股|\bcny\b|\brmb\b|[¥￥]|(?<![美港多纪单])元(?![素年旦气件]))", s):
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
    tol_display = (max(0.05, ulp_half, abs(fig.value) * 0.01) if (fig.label_hint == "derived" and fig.value != 0) else max(0.05, ulp_half)) if (fig_dim == "pct" and src_dim == "pct") else ulp_half
    fig_eff_scale = fig.scale if fig.scale > 1.0 else UNIT_BASE.get(fig.unit, (1.0, ""))[0]
    tol_base = tol_display * fig_eff_scale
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
                if abs(lo_b - s_lo_b) <= tol_base * 1.0001 and abs(hi_b - s_hi_b) <= tol_base * 1.0001:
                    return True, False, 0.0
            return False, False, abs(fig_base - src_base)
        if src_range is not None:
            return False, False, abs(fig_base - src_base)
        if fig_base * src_base < 0:
            return False, False, abs(fig_base - src_base)
        if abs(fig_base - src_base) <= tol_base * 1.0001:
            return True, False, 0.0
        return False, False, abs(fig_base - src_base)

    if abs(fig.value - eff_v) <= max(0.05, ulp_half) * 1.0001:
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
        if loc.get("range_low") is not None and loc.get("range_high") is not None:
            return False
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
        ulp_half = 0.5 * (10.0 ** (-fig.decimals))
        tol_display = (max(0.05, ulp_half, abs(fig.value) * 0.01) if (fig.label_hint == "derived" and fig.value != 0) else max(0.05, ulp_half)) if fd == "pct" else ulp_half
        fig_eff_scale = fig.scale if fig.scale > 1.0 else UNIT_BASE.get(fig.unit, (1.0, ""))[0]
        tol_base = tol_display * fig_eff_scale * 1.0002 + 1e-9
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
        return self._merged_cells


def _dims_compatible_for_multiple(dim_a: str, dim_b: str) -> bool:
    if dim_a == dim_b and dim_a not in ("unknown_currency", "unknown_per_share", "pct", "x"):
        return True
    if any({dim_a, dim_b} == {c, f"{c}_per_share"} for c in ("USD", "CNY", "HKD", "TWD", "EUR", "GBP", "JPY")):
        return True
    return {dim_a, dim_b} <= {"count", "other"}


def verify_derived_formula(fig: ExtractedFigure, formula: str, op_a: ExtractedFigure, op_b: ExtractedFigure) -> tuple[bool, str]:
    """Pure arithmetic and unit-compatibility verification for a model-supplied derived formula and two operands."""
    f_kind = (formula or "").strip().lower()
    if f_kind not in ("ratio", "growth", "variance", "diff", "sum", "multiple", "bp_diff"):
        return False, f"不支持的推算公式 {formula!r}"
    val_a, dim_a = _to_base(op_a.value, op_a.unit, op_a.scale, op_a.currency)
    val_b, dim_b = _to_base(op_b.value, op_b.unit, op_b.scale, op_b.currency)
    same_amt = dim_a == dim_b and dim_a not in ("unknown_currency", "unknown_per_share", "pct", "x")
    if f_kind == "bp_diff":
        if dim_a != "pct" or dim_b != "pct" or fig.unit not in ("bp", "bps", "pct"):
            return False, "基点/百分点变动推算要求两个操作数均为百分比"
        return values_within_tolerance(fig, val_a - val_b, "pct")[0], f"({op_a.raw} - {op_b.raw}) = {val_a - val_b:+.2f}pp"
    if f_kind == "ratio":
        if not same_amt or val_b == 0:
            return False, "占比/比率推算要求两个同量纲非零数值"
        calc = (val_a / val_b) * 100.0
        return values_within_tolerance(fig, calc, "pct")[0], f"{op_a.raw} / {op_b.raw} = {calc:.2f}%"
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
    if re.search(r"(?:\bbps\b|\bbp\b|基点)", low):
        return "bp"
    if low in ("%", "pct") or re.search(r"(?:[（\(\[【]\s*(?:%|pct)\s*[）\)\]】]|单位\s*[：:]\s*(?:%|pct\b))", low):
        return "pct"
    if low in ("x", "倍") or re.search(r"(?:[（\(\[【]\s*(?:x|倍)\s*[）\)\]】]|单位\s*[：:]\s*(?:x|倍))", low):
        return "x"
    mag = (
        "bn" if re.search(r"(?:十亿|\bbillions?\b|\bbn\b|(?:us\$|hk\$|\$|\busd|\bhkd|\bcny|\brmb)[\s_]*b\b|\(\s*b\s*\))", low)
        else ("100mn" if re.search(r"(?<![十百千万])亿", low)
              else ("mn" if re.search(r"(?:百万|\bmillions?\b|\bmn\b|(?:us\$|hk\$|\$|\busd|\bhkd|\bcny|\brmb)[\s_]*m\b|\(\s*m\s*\))", low) else None))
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
    m = re.search(r"单位\s*[：:]\s*(.+)", (text or "").strip())
    return _parse_unit_from_label_text(f"单位：{m.group(1).strip()}") if m else None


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


def _normalize_model_spec(m_spec: str) -> str:
    s = (m_spec or "").strip()
    if "#" in s:
        path_part, rest = s.split("#", 1)
    elif "!" in s:
        path_part, rest = s.split("!", 1)
    else:
        return s
    if "!" in rest:
        sh, coord = rest.split("!", 1)
        return f"{path_part.strip()}#{sh.strip()}!{_normalize_cell_coord(coord)}"
    return f"{path_part.strip()}#{_normalize_cell_coord(rest)}"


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
        for r in range(1, min(row_idx, 6)):
            for c in range(1, 4):
                h_coord = f"{_col_idx_to_letters(c)}{r}"
                if (h_elem := cells.get(h_coord)) is not None:
                    h_val, h_err = _decode_cell_element(h_elem, shared_strings, h_coord)
                    if h_err is None and isinstance(h_val, str) and h_val.strip():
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
                for sname, spath in sheets:
                    if sname == sheet_name or (not target_ws_path and sname.lower() == sheet_name.lower()):
                        target_ws_path, resolved_sheet = spath, sname
                        if sname == sheet_name:
                            break
                if not target_ws_path:
                    return ModelCellReadResult(None, None, f"模型文件中没有工作表 {sheet_name}")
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
# Deterministic citation existence & readability check
# ---------------------------------------------------------------------------


def _broken(fig: ExtractedFigure, hint: str, keys: list[str] | None = None) -> MatchOutcome:
    return MatchOutcome(figure=fig, matched=False, reason="unverified", hint=hint, lock_unverified=True, unverified_category="来源不可读", broken_ref_keys=list(keys or ()))


def _source_read_uncertain(fig: ExtractedFigure, hint: str) -> MatchOutcome:
    return MatchOutcome(figure=fig, matched=False, reason="uncertain", hint=hint, lock_unverified=True, incomplete_reason="source_read_error")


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


def _check_target_exists(
    fig: ExtractedFigure, target_ref: str, *,
    evidence_by_id: dict[str, dict[str, Any]], prov_map: dict[str, dict[str, Any]],
    facts_map: dict[str, dict[str, Any]], cells_map: dict[str, dict[str, Any]],
    draft_path: str = "", _visited: set[str] | None = None, _scoped_path: str | None = None,
    source_read_errors: dict[str, Any] | None = None,
) -> MatchOutcome | None:
    if target_ref.startswith("f:") or re.match(r"^(?:[\w./-]+[./])?facts\.md#", target_ref, re.IGNORECASE):
        raw_ref = target_ref[2:].strip() if target_ref.startswith("f:") else target_ref.strip()
        exp_path = _scoped_path
        if "#" in raw_ref:
            raw_p, fid = raw_ref.split("#", 1)
            fid = fid.strip()
            if raw_p.strip().startswith("/"):
                return _broken(fig, f"脚注 {target_ref} 用了绝对路径；facts 台账引用请写工作区相对路径")
            norm_p = posixpath.normpath(raw_p.strip()).removeprefix("./")
            exp_path = norm_p if norm_p not in ("", ".") else "facts.md"
        else:
            fid = raw_ref
        lookup_key = f"{exp_path}#{fid}" if exp_path else fid
        visited = set(_visited or ())
        if lookup_key in visited:
            return _broken(fig, f"事实台账条目 {lookup_key} 存在循环引用（{target_ref}）")
        visited.add(lookup_key)
        frow = facts_map.get(lookup_key) if exp_path else (facts_map.get(fid) if facts_map.get(fid) and not facts_map[fid].get("scoped_only") else None)
        if not frow:
            return _broken(fig, f"事实台账中没有条目 {lookup_key}，请检查引用的键名和对应的 facts.md 文件", [f"f:{lookup_key}"])
        ref_str = str(frow.get("ref") or "").strip()
        if ref_str.startswith(("evidence:", "model:", "prov:", "f:")) or re.match(r"^(?:[\w./-]+[./])?facts\.md#", ref_str, re.IGNORECASE):
            return _check_target_exists(
                fig, ref_str, evidence_by_id=evidence_by_id, prov_map=prov_map, facts_map=facts_map,
                cells_map=cells_map, draft_path=draft_path, _visited=visited, _scoped_path=exp_path,
                source_read_errors=source_read_errors,
            )
        return _broken(fig, f"事实台账条目 {lookup_key} 没有可用的数值") if frow.get("value") is None else None

    if target_ref.startswith("evidence:"):
        eid = target_ref.split(":", 1)[1].strip()
        ev = evidence_by_id.get(eid)
        if not ev:
            norm_eid = eid.replace("-", "").upper()
            for k_id, v_ev in evidence_by_id.items():
                if k_id.replace("-", "").upper() == norm_eid:
                    ev, eid = v_ev, k_id
                    break
        if not ev:
            if (source_read_errors or {}).get("thesis"):
                return _source_read_uncertain(fig, f"证据库（thesis）读取失败，无法确认 {target_ref} — 交由 PM 决定")
            return _broken(fig, f"Evidence {eid} not found in thesis.json", [f"evidence:{eid}"])
        if _is_legacy_thesis_evidence(ev):
            return _broken(fig, "旧认知中的说法，尚未用原始来源核实")
        if _is_draft_self_ref(_extract_evidence_ref_path(ev), draft_path) and not (ev.get("figures") or []):
            return _broken(fig, f"证据 {eid} 的来源指向草稿自身，不能用于核实")
        return None

    if target_ref.startswith("model:"):
        m_spec = target_ref.split(":", 1)[1].strip()
        ci = cells_map.get(m_spec) or cells_map.get(_normalize_model_spec(m_spec)) or cells_map.get(m_spec.replace("!", "#", 1)) or cells_map.get(m_spec.replace("#", "!", 1))
        if not ci:
            return _broken(fig, f"Model cell {m_spec} not found", [f"model:{m_spec}"])
        if ci.get("error"):
            return _broken(fig, str(ci["error"]))
        if ci.get("recalculated") is False:
            return _broken(fig, f"Model {m_spec} has recalculated=false in models.json; run recalc.py first")
        return _broken(fig, f"Model cell {m_spec} has no numeric value") if ci.get("value") is None else None

    if target_ref.startswith("prov:"):
        pid = target_ref.split(":", 1)[1].strip()
        _resolved_pid, prec = resolve_provenance_target(pid, prov_map)
        if not prec:
            if (source_read_errors or {}).get("provenance"):
                return _source_read_uncertain(fig, f"来源记录（provenance）读取失败，无法确认 {target_ref} — 交由 PM 决定")
            return _broken(fig, f"Provenance record {pid} not found", [f"prov:{pid}"])
        return _broken(fig, f"来源记录 {pid} 指向草稿自身，不能用于核实") if _is_draft_provenance_record(prec, draft_path) else None

    return None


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
    cells_map = _merge_model_cells_with_models_doc(model_cells, models_doc)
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

        broken_hints: list[str] = []
        broken_keys: list[str] = []
        uncertain_hints: list[str] = []
        if fig.duplicate_citations:
            broken_hints.append(f"{'、'.join(fig.duplicate_citations)} 在引用表中重复定义")
            broken_keys.extend(k for k in fig.duplicate_citations if k not in broken_keys)
        if fig.missing_citations:
            broken_hints.append(f"{'、'.join(fig.missing_citations)} 在引用表中没有对应项")
            broken_keys.extend(k for k in fig.missing_citations if k not in broken_keys)
        for t in targets:
            if (err_out := _check_target_exists(
                fig, t, evidence_by_id=evidence_by_id, prov_map=prov_map, facts_map=facts_map,
                cells_map=cells_map, draft_path=draft_path, source_read_errors=source_read_errors,
            )) is not None:
                if err_out.reason == "uncertain":
                    if err_out.hint and err_out.hint not in uncertain_hints:
                        uncertain_hints.append(err_out.hint)
                else:
                    if err_out.hint and err_out.hint not in broken_hints:
                        broken_hints.append(err_out.hint)
                    broken_keys.extend(k for k in err_out.broken_ref_keys if k not in broken_keys)
        if broken_hints:
            outcomes.append(_broken(fig, "；".join(broken_hints), broken_keys))
        elif uncertain_hints:
            outcomes.append(_source_read_uncertain(fig, "；".join(uncertain_hints)))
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
        chunks.append(body[start:end])
        if end >= n:
            break
        eff_overlap = min(overlap_chars, max(0, (end - start) // 4))
        start = max(start + 1, end - eff_overlap)
    return chunks


def _extract_hit_window(
    body: str, fig: ExtractedFigure, *, window: int = 1000, source_cache: SourceParseCache | None = None,
    q_tokens: set[str] | None = None, has_val_hit: bool | None = None,
) -> str:
    if not body or len(body) <= window:
        return body
    hit_span: tuple[int, int] | None = None
    if fig.raw:
        if (wm := re.search(rf"(?<![0-9.+\-−]){re.escape(fig.raw)}(?![0-9.+\-−])", body)) is not None:
            hit_span = (wm.start(), wm.end())
        elif (idx := body.find(fig.raw)) >= 0:
            hit_span = (idx, idx + len(fig.raw))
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
    if hit_span is None and fig.period and (fp := normalize_period(fig.period)) and (idx := body.lower().find(fp.lower())) >= 0:
        hit_span = (idx, idx + len(fp))
    if hit_span is None and q_tokens:
        low_body = body.lower()
        for tok in sorted(q_tokens, key=len, reverse=True):
            if len(tok) >= 2 and (idx := low_body.find(tok)) >= 0:
                hit_span = (idx, idx + len(tok))
                break
    if hit_span is None:
        return body[:window]
    start = max(0, (hit_span[0] + hit_span[1]) // 2 - window // 2)
    end = min(len(body), start + window)
    return body[max(0, end - window) : end]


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


def _expand_cited_targets(raw_targets: set[str], facts_ledger: dict[str, dict[str, Any]] | None) -> set[str]:
    expanded, queue, seen = set(raw_targets), list(raw_targets), set()
    if not facts_ledger:
        return expanded
    while queue:
        t = queue.pop()
        if t in seen:
            continue
        seen.add(t)
        if t.startswith("f:") or re.match(r"^(?:[\w./-]+[./])?facts\.md#", t, re.IGNORECASE):
            raw_ref = t[2:].strip() if t.startswith("f:") else t.strip()
            frow = facts_ledger.get(raw_ref)
            if not frow and "#" in raw_ref:
                p_part, fid_part = raw_ref.split("#", 1)
                frow = facts_ledger.get(f"{posixpath.normpath(p_part.strip()).removeprefix('./')}#{fid_part.strip()}")
            if isinstance(frow, dict) and (sub := str(frow.get("ref") or "").strip()) and sub not in expanded:
                expanded.add(sub)
                queue.append(sub)
    return expanded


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


_SCOPED_FACTS_TARGET_RE = re.compile(r"^(?:[\w./-]+[./])?facts\.md#", re.IGNORECASE)


def _is_structured_citation_target(target: str) -> bool:
    t = (target or "").strip()
    return t.startswith(("evidence:", "model:", "prov:", "f:")) or bool(_SCOPED_FACTS_TARGET_RE.match(t))


def retrieve_candidate_sources(
    fig: ExtractedFigure, *,
    thesis_doc: dict[str, Any] | None = None, models_doc: dict[str, Any] | None = None,
    model_cells: dict[str, dict[str, Any]] | None = None, provenance_records: dict[str, dict[str, Any]] | None = None,
    facts_ledger: dict[str, dict[str, Any]] | None = None, metric_aliases: dict[str, list[str]] | None = None,
    limit: int | None = None, source_cache: SourceParseCache | None = None,
    evidence_ref_bodies: dict[str, str] | None = None, draft_path: str = "",
) -> list[dict[str, Any]]:
    """Wide-recall candidate source snippets for model-first judging.

    - Figures with structured explicit citations (``evidence:``, ``model:``, ``prov:``, ``f:``,
      ``facts.md#``) recall ONLY their cited target source(s) (never truncated by ``limit``),
      matching mechanical verification which rejects uncited sources for footnoted figures.
    - Uncited figures recall candidates ranked by relevance; when ``limit`` is set, zero-signal
      noise records are excluded and top value/raw hits are preserved alongside top keyword/alias
      hits so batching stays compact without hurting conflict or match recall.
    """
    cache = source_cache if source_cache is not None else SourceParseCache()
    all_entries: list[tuple[tuple[int, int, int, int, int, int], int, dict[str, Any]]] = []
    fig_p = normalize_period(fig.period)
    raw_fn = {t.strip() for t in (fig.footnote_targets or []) if t and t.strip()} | ({fig.footnote_target.strip()} if fig.footnote_target and fig.footnote_target.strip() else set())
    fn_targets = _expand_cited_targets(raw_fn, facts_ledger)
    cited_only = any(_is_structured_citation_target(t) for t in fn_targets)
    fn_targets_norm = {t.replace("-", "").upper() for t in fn_targets}
    fn_model_norms = {_normalize_model_spec(t.split(":", 1)[1]) for t in fn_targets if t.startswith("model:")}
    fn_facts_norms: set[str] = set()
    for t in fn_targets:
        if t.startswith("f:"):
            fn_facts_norms.add(t[2:].strip())
        elif _SCOPED_FACTS_TARGET_RE.match(t) and "#" in t:
            p_part, fid_part = t.split("#", 1)
            fn_facts_norms.add(t)
            fn_facts_norms.add(f"{posixpath.normpath(p_part.strip()).removeprefix('./')}#{fid_part.strip()}")
    prov_map = provenance_records or {}
    cited_prov_ids: set[str] = set()
    for t in fn_targets:
        if t.startswith("prov:"):
            r_pid, _ = resolve_provenance_target(t.split(":", 1)[1].strip(), prov_map)
            if r_pid:
                cited_prov_ids.add(r_pid)

    loc = fig.location or {}
    q_text = " ".join(str(x or "") for x in (fig.metric, loc.get("row"), loc.get("col"), loc.get("sentence")))
    q_tokens, q_aliases = _extract_recall_tokens(q_text), _alias_groups_in_text(q_text, metric_aliases)

    def _add(fn_hit: int, text: str, per_hit: int, val_hit: int, raw_hit: int, entry: dict[str, Any]) -> None:
        kw_ov = len(q_tokens & cache.recall_tokens(text)) if (q_tokens and text) else 0
        al_hit = int(bool(q_aliases & cache.alias_groups(text, metric_aliases))) if (q_aliases and text) else 0
        all_entries.append(((fn_hit, kw_ov, al_hit, per_hit, val_hit, raw_hit), -(len(all_entries) + 1), entry))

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
        fn_hit = int(f"evidence:{eid}" in fn_targets or f"EVIDENCE:{eid.replace('-', '').upper()}" in fn_targets_norm)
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
        if ref_body:
            rv, rp = _text_vp(ref_body)
            val_hit, per_hit = max(val_hit, rv), max(per_hit, rp)
            raw_hit = max(raw_hit, int(bool(fig.raw and fig.raw in ref_body)))
            if fn_hit and len(ref_body) > 1000 and not (val_hit or raw_hit):
                ref_chunks = split_text_into_chunks(ref_body, max_tokens_per_chunk=3500, overlap_chars=120)
                for c_idx, chunk_txt in enumerate(ref_chunks):
                    prefix = f"{base_combined} | " if (c_idx == 0 and base_combined) else ""
                    chunk_combined = f"{prefix}Ref({ref_path}) [{c_idx + 1}/{len(ref_chunks)}]: {chunk_txt}".strip(" |")
                    _add(fn_hit, chunk_combined, per_hit, val_hit, raw_hit, {
                        "source_id": eid, "ref": f"evidence:{eid}", "kind": "evidence",
                        "source_identity": ev_identity, "text": chunk_combined, "is_cited": True,
                        "source_truncated": False,
                    })
                continue
            ref_snip = _extract_hit_window(ref_body, fig, window=1000 if fn_hit else 500, source_cache=cache, q_tokens=q_tokens, has_val_hit=bool(rv))
            combined = f"{base_combined} | Ref({ref_path}): {ref_snip}".strip(" |")
            truncated = len(ref_body) > len(ref_snip)
        else:
            combined = base_combined
            truncated = False
        if combined:
            _add(fn_hit, combined, per_hit, val_hit, raw_hit, {
                "source_id": eid, "ref": f"evidence:{eid}", "kind": "evidence",
                "source_identity": ev_identity, "text": combined, "is_cited": bool(fn_hit),
                "source_truncated": truncated,
            })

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

    # 2. models.json + model_cells
    if not cited_only or fn_model_norms:
        seen_models: set[str] = set()
        for m_spec, c_info in cache.merged_model_cells(model_cells, models_doc).items():
            if c_info.get("error") or c_info.get("value") is None:
                continue
            norm_spec = _normalize_model_spec(m_spec)
            if norm_spec in seen_models:
                continue
            seen_models.add(norm_spec)
            fn_hit = int(f"model:{m_spec}" in fn_targets or f"model:{norm_spec}" in fn_targets or norm_spec in fn_model_norms)
            if cited_only and not fn_hit:
                continue
            cu_obj = c_info.get("unit")
            cu: str = cu_obj if isinstance(cu_obj, str) and cu_obj else "other"
            c_cur = getattr(cu_obj, "currency", None) or c_info.get("currency")
            s_ratio = bool(c_info.get("stored_as_ratio") or c_info.get("pct_from_number_format") or getattr(cu_obj, "stored_as_ratio", False) or getattr(cu_obj, "is_pct_number_format", False))
            val_hit = 0
            try:
                val_hit = int(values_within_tolerance(fig, float(c_info["value"]), cu, stored_as_ratio=s_ratio, src_currency=None if s_ratio else c_cur)[0])
            except (TypeError, ValueError):
                pass
            c_text = _format_model_cell_text(norm_spec, c_info)
            _add(fn_hit, c_text, int(bool(fig_p and normalize_period(c_info.get("period")) == fig_p)), val_hit, 0, {
                "source_id": norm_spec, "ref": f"model:{norm_spec}", "kind": "model", "text": c_text,
                "cell_value": float(c_info["value"]), "cell_unit": "pct" if s_ratio else cu,
                "cell_currency": None if s_ratio else c_cur, "stored_as_ratio": s_ratio,
                "source_sha256": str(c_info.get("sha256") or ""), "is_cited": bool(fn_hit),
            })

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
                })
        else:
            if not fn_hit and limit is not None and not (val_hit or raw_hit or per_hit):
                if (not q_tokens or not (q_tokens & cache.recall_tokens(body))) and (
                    not q_aliases or not (q_aliases & cache.alias_groups(body, metric_aliases))
                ):
                    continue
            p_text = _extract_hit_window(body, fig, window=1000 if fn_hit else 500, source_cache=cache, q_tokens=q_tokens, has_val_hit=bool(val_hit))
            _add(fn_hit, p_text, per_hit, val_hit, raw_hit, {
                "source_id": pid, "ref": f"prov:{pid}", "kind": "prov", "text": p_text,
                "source_sha256": sha, "is_cited": bool(fn_hit), "source_truncated": len(body) > len(p_text),
            })

    # 4. facts_ledger
    if not cited_only or fn_facts_norms:
        for fid, frow in (facts_ledger or {}).items():
            if not isinstance(frow, dict):
                continue
            fn_hit = int(f"f:{fid}" in fn_targets or fid in fn_targets or fid in fn_facts_norms)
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
            _add(fn_hit, f_text, int(bool(fig_p and fp == fig_p)), val_hit, 0, {"source_id": fid, "ref": f"f:{fid}", "kind": "facts", "text": f_text, "is_cited": bool(fn_hit)})

    all_entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    if cited_only or limit is None:
        return [item[2] for item in all_entries]

    # Bounded recall for uncited figures: drop completely zero-signal records, take top `cap`
    # by relevance, and reserve up to 2 additional exact value/raw hits so prose-heavy records
    # never crowd out numeric matches.
    relevant = [item for item in all_entries if any(item[0])]
    cap = max(1, int(limit))
    selected_items = relevant[:cap]
    selected_keys = {(str(it[2].get("source_id") or ""), str(it[2].get("text") or "")) for it in selected_items}
    val_bonus = 0
    for item in relevant[cap:]:
        key, _, entry = item
        if key[4] or key[5]:  # val_hit or raw_hit
            ek = (str(entry.get("source_id") or ""), str(entry.get("text") or ""))
            if ek not in selected_keys:
                selected_items.append(item)
                selected_keys.add(ek)
                val_bonus += 1
                if val_bonus >= 2:
                    break
    return [item[2] for item in selected_items]
