#!/usr/bin/env python3
"""Isolated consensus snapshot writer and House-vs-Consensus diff generator (modeling v2 §5.2, §8.7).

Rules enforced:
- Independent modeling first, consensus comparison second.
- ``write-snapshot`` writes ONLY into the isolated consensus snapshot zone (never touches
  any House forecast cell in Model/Valuation/Key Metrics sheets) and preserves all
  existing OOXML ``<v>`` caches and ``<calcPr>``.
- ``diff`` aligns 5 accounting/reporting dimensions (FY end, currency, GAAP/Non-GAAP,
  ordinary vs ADS, reflects latest earnings), applies §5.2 / §8.7 thresholds (including
  the <3% margin breakeven ±150bp rule), binds output to live ``model_sha256``, and writes
  ``<R>/model_dump/consensus-diff.json`` + ``<R>/model_dump/consensus-diff.md``.

Usage:
    python3 model_consensus.py write-snapshot --model <model.xlsx> --ticker <TICKER> --consensus <consensus.json> [--sheet "vs Consensus"]
    python3 model_consensus.py diff --model <model.xlsx> --ticker <TICKER> --research-dir <R> [--consensus <consensus.json>] [--thresholds <json>]

Standalone script (stdlib + openpyxl + lxml only).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from typing import Any
import zipfile

from lxml import etree
import openpyxl
from openpyxl.utils import get_column_letter

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import model_basis as model_basis_mod  # noqa: E402
import model_edit  # noqa: E402
import model_fingerprint  # noqa: E402
import model_style  # noqa: E402
import model_xlsx_hooks  # noqa: E402

DEFAULT_THRESHOLDS: dict[str, float] = {
    "revenue_pct": 0.05,
    "profit_eps_pct": 0.10,
    "segment_revenue_pct": 0.08,
    "opex_ratio_bp": 200.0,
    "breakeven_margin_abs": 0.03,
    "breakeven_margin_bp": 150.0,
}

_GROUP_METRIC_EXACT: dict[str, tuple[str, ...]] = {
    "total_revenue": (
        "total revenue",
        "revenue",
        "net revenue",
        "net revenues",
        "total net revenues",
        "group revenue",
        "consolidated revenue",
        "总收入",
        "营业总收入",
        "营业收入",
        "集团总收入",
        "集团收入",
    ),
    "operating_income": (
        "operating income",
        "operating profit",
        "group operating income",
        "group operating profit",
        "consolidated operating income",
        "ebit",
        "营业利润",
        "集团营业利润",
    ),
    "net_income": (
        "net income",
        "net profit",
        "group net income",
        "net income attributable to shareholders",
        "归母净利润",
        "净利润",
    ),
    "diluted_eps": (
        "diluted eps",
        "eps",
        "epads",
        "diluted epads",
        "每股收益",
        "稀释每股收益",
    ),
    "gross_profit": ("gross profit", "group gross profit", "毛利", "毛利润"),
    "operating_expenses_ratio": ("opex %", "operating expenses %", "opex ratio", "费用率"),
}

_SEGMENT_METRIC_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("operating income", "operating_income"),
    ("operating profit", "operating_income"),
    ("gross profit", "gross_profit"),
    ("net revenues", "revenue"),
    ("net revenue", "revenue"),
    ("revenue", "revenue"),
    ("ebitda", "ebitda"),
    ("ebit", "operating_income"),
    ("margin", "margin"),
    ("营业利润", "operating_income"),
    ("毛利", "gross_profit"),
    ("收入", "revenue"),
)

_GROUP_PREFIX_WORDS = frozenset({"total", "group", "consolidated", "net", "总", "集团", "合并", "营业"})
_SEG_FILLER_RE = re.compile(r"\b(?:segment|division|business)\b|分部|业务", re.IGNORECASE)


def _slugify_key(text: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "_", text.strip().lower()).strip("_")


def _normalize_metric_key(name: str, segment: str | None = None) -> str:
    """Normalize ``(segment, metric)`` while preserving distinct segment identities.

    Ensures ``Cloud Revenue`` (``cloud::revenue``), ``Retail Revenue`` (``retail::revenue``),
    and ``Total Revenue`` (``total_revenue``) NEVER collide across snapshot writes, diff, or C04.
    """
    raw = str(name or "").strip()
    # Strip leading hierarchy prefixes joined by '|' (e.g. 'Segment Reporting | Cloud Revenue')
    if "|" in raw:
        parts = [p.strip() for p in raw.split("|") if p.strip()]
        raw = parts[-1] if parts else raw
    low = " ".join(raw.lower().split())

    if segment and str(segment).strip():
        seg_raw = str(segment).strip().lower()
        seg_clean = _SEG_FILLER_RE.sub(" ", seg_raw)
        seg_slug = _slugify_key(seg_clean)
        seg_tokens = set(seg_clean.split())
        if not seg_slug or seg_slug in _GROUP_PREFIX_WORDS or (seg_tokens and seg_tokens <= _GROUP_PREFIX_WORDS):
            return _normalize_metric_key(low)
        base_m = _normalize_metric_key(low)
        if "::" in base_m:
            existing_seg, existing_metric = base_m.split("::", 1)
            if existing_seg == seg_slug:
                return base_m
            if existing_seg.startswith(seg_slug + "_") or seg_slug.startswith(existing_seg + "_"):
                return f"{seg_slug}::{existing_metric}"
        if base_m.startswith(seg_slug + "_"):
            stripped = base_m[len(seg_slug) + 1 :]
            if stripped:
                base_m = _normalize_metric_key(stripped.replace("_", " "))
        if base_m == "total_revenue":
            base_m = "revenue"
        return f"{seg_slug}::{base_m}"

    # 1. Exact group-level metric match
    for canon, aliases in _GROUP_METRIC_EXACT.items():
        if low == canon or low in aliases:
            return canon

    # 2. Segment-qualified metric (e.g. "Cloud Revenue", "Retail Segment Revenue", "JD Retail Operating Profit")
    for suffix, base_metric in _SEGMENT_METRIC_SUFFIXES:
        if low.endswith(suffix) and len(low) > len(suffix):
            prefix = low[: -len(suffix)].strip(" -:|/")
            if not prefix:
                continue
            prefix_tokens = set(prefix.split())
            if prefix in _GROUP_PREFIX_WORDS or (prefix_tokens and prefix_tokens <= _GROUP_PREFIX_WORDS):
                return "total_revenue" if base_metric == "revenue" else base_metric
            seg_clean = _SEG_FILLER_RE.sub(" ", prefix)
            seg_slug = _slugify_key(seg_clean)
            if seg_slug:
                return f"{seg_slug}::{base_metric}"

    return _slugify_key(low)


def _metric_category(metric_key: str, raw_category: str | None = None) -> str:
    if raw_category:
        return str(raw_category).strip().lower()
    if metric_key == "total_revenue":
        return "revenue"
    if metric_key.endswith("::revenue") or ("segment" in metric_key and "revenue" in metric_key):
        return "segment_revenue"
    if metric_key in ("operating_income", "net_income", "diluted_eps") or metric_key.endswith("::operating_income"):
        return "profit_eps"
    if "ratio" in metric_key or "margin" in metric_key or "费用率" in metric_key:
        return "opex_ratio"
    return "profit_eps"


def _find_consensus_sheet(wb: openpyxl.Workbook, preferred: str | None = None) -> str | None:
    if preferred and preferred in wb.sheetnames:
        return preferred
    for name in wb.sheetnames:
        low = name.lower()
        if any(k in low for k in ("vs consensus", "street vs house", "consensus")):
            return name
    return None


def _is_house_sheet(sheet_name: str) -> bool:
    low = sheet_name.lower()
    return not any(k in low for k in ("vs consensus", "street vs house", "consensus"))


def _detect_consensus_table_layouts(ws: Any) -> list[dict[str, Any]]:
    """Detect all safe consensus comparison tables on ``ws`` by scanning header rows.

    Returns a list of layout dicts ``{header_row, data_start_row, data_end_row, period_col,
    metric_col, house_col, consensus_col, diff_col, source_col, date_col, rationale_col}``
    that pass safety checks (distinct columns, no formulas in writable snapshot/metadata cols).
    """
    header_rows: list[dict[str, Any]] = []
    for r in range(1, ws.max_row + 1):
        cols: dict[str, int] = {}
        for c in range(1, ws.max_column + 1):
            v = ws.cell(r, c).value
            if not isinstance(v, str) or not v.strip():
                continue
            vl = " ".join(v.strip().lower().split())
            if "period_col" not in cols and any(k in vl for k in ("period", "期间", "fiscal", "quarter")):
                cols["period_col"] = c
            elif "metric_col" not in cols and any(k in vl for k in ("metric", "line item", "item", "指标", "科目", "项目")):
                cols["metric_col"] = c
            elif "diff_col" not in cols and any(k in vl for k in ("diff", "vs", "差异", "spread", "variance")):
                if "isolated reference zone" not in vl:
                    cols["diff_col"] = c
            elif "house_col" not in cols and any(k in vl for k in ("house", "our est", "model", "本方", "我们")):
                cols["house_col"] = c
            elif "consensus_col" not in cols and any(k in vl for k in ("consensus", "street", "外部预期", "一致预期")):
                if not any(ex in vl for ex in ("vs", "diff", "差异", "house", "我们", "rationale", "理由", "isolated reference zone")):
                    cols["consensus_col"] = c
            elif "source_col" not in cols and any(k in vl for k in ("source", "来源")):
                cols["source_col"] = c
            elif "date_col" not in cols and any(k in vl for k in ("as-of", "as of", "date", "日期")):
                cols["date_col"] = c
            elif "rationale_col" not in cols and any(k in vl for k in ("rationale", "reason", "note", "理由", "说明")):
                cols["rationale_col"] = c
        if {"period_col", "metric_col", "consensus_col"} <= set(cols):
            header_rows.append({"header_row": r, **cols})

    layouts: list[dict[str, Any]] = []
    for idx, hdr in enumerate(header_rows):
        h_row = int(hdr["header_row"])
        next_h = int(header_rows[idx + 1]["header_row"]) if idx + 1 < len(header_rows) else ws.max_row + 1
        # Determine contiguous end of this table block
        data_end = h_row
        for r in range(h_row + 1, next_h):
            p_v = ws.cell(r, hdr["period_col"]).value
            m_v = ws.cell(r, hdr["metric_col"]).value
            c_v = ws.cell(r, hdr["consensus_col"]).value
            if p_v is None and m_v is None and c_v is None:
                break
            data_end = r

        # Safety guard: consensus_col MUST NOT contain formulas (would indicate House/diff formula col!)
        cons_col = int(hdr["consensus_col"])
        has_formula_in_cons = False
        for r in range(h_row + 1, data_end + 1):
            val = ws.cell(r, cons_col).value
            if isinstance(val, str) and val.strip().startswith("="):
                has_formula_in_cons = True
                break
        if has_formula_in_cons:
            continue

        # Also validate optional writable metadata cols don't contain formulas or collide with house/diff
        protected_cols = {hdr.get("house_col"), hdr.get("diff_col")} - {None}
        safe_layout = dict(hdr)
        for opt_k in ("source_col", "date_col", "rationale_col"):
            oc = safe_layout.get(opt_k)
            if oc is None:
                continue
            if oc in protected_cols:
                safe_layout.pop(opt_k, None)
                continue
            for r in range(h_row + 1, data_end + 1):
                ov = ws.cell(r, int(oc)).value
                if isinstance(ov, str) and ov.strip().startswith("="):
                    safe_layout.pop(opt_k, None)
                    break

        safe_layout["data_start_row"] = h_row + 1
        safe_layout["data_end_row"] = data_end
        layouts.append(safe_layout)
    return layouts


def _eval_simple_diff_formula(
    expr: str,
    house_coord: str,
    cons_coord: str,
    house_val: float | None,
    cons_val: float,
) -> float | None:
    """Evaluate standard House-vs-Consensus diff formulas directly without LibreOffice."""
    if not expr or not expr.startswith("=") or house_val is None:
        return None
    norm = "".join(expr[1:].upper().replace("$", "").split())
    h = house_coord.upper()
    c = cons_coord.upper()
    # Unwrap IF(OR(C="",C=0),"",<inner>) or IFERROR(<inner>,...)
    m_if = re.match(r'^IF\(OR\([^)]+\),"",(.+)\)$', norm)
    if m_if:
        norm = m_if.group(1)
    m_ife = re.match(r'^IFERROR\((.+),[^,]+\)$', norm)
    if m_ife:
        norm = m_ife.group(1)

    if norm in (f"({h}-{c})/ABS({c})", f"({h}-{c})/{c}"):
        denom = abs(cons_val) if "ABS(" in norm else cons_val
        return (house_val - cons_val) / denom if abs(denom) > 1e-12 else None
    if norm in (f"({h}/{c})-1", f"{h}/{c}-1"):
        return (house_val / cons_val) - 1.0 if abs(cons_val) > 1e-12 else None
    if norm in (f"{h}-{c}", f"({h}-{c})"):
        return house_val - cons_val
    if norm in (f"{c}-{h}", f"({c}-{h})"):
        return cons_val - house_val
    return None


def _refresh_consensus_diff_caches(
    xlsx_path: Path,
    sheet_name: str,
    donor_path: Path,
    diff_targets: list[dict[str, Any]],
) -> list[str]:
    """Recompute or clear stale ``<v>`` caches on diff formula cells affected by snapshot updates."""
    if not diff_targets:
        return []
    donor_cells = model_xlsx_hooks._extract_donor_cells(donor_path)
    infos, payload = model_xlsx_hooks._read_package(xlsx_path)
    parts = model_xlsx_hooks._sheet_parts(payload)
    part = parts.get(sheet_name)
    if not part or part not in payload:
        return []

    root = etree.fromstring(payload[part], model_xlsx_hooks._XML)
    sml = model_xlsx_hooks._SML
    by_ref = {(c.get("r") or "").upper(): c for c in root.iter(f"{{{sml}}}c") if c.get("r")}
    refreshed: list[str] = []
    changed = False

    def _resolve_house_val(house_ref: str) -> float | None:
        # First check current sheet cell <v> (already restored from donor for house_col)
        hc_el = by_ref.get(house_ref)
        if hc_el is not None:
            v_el = hc_el.find(f"{{{sml}}}v")
            if v_el is not None and v_el.text is not None:
                try:
                    return float(v_el.text)
                except ValueError:
                    pass
            # If house cell is a simple cross-sheet link (e.g. ='Model - JD'!G6), read referenced donor <v>
            f_el = hc_el.find(f"{{{sml}}}f")
            if f_el is not None and f_el.text:
                refs = model_fingerprint.extract_formula_refs("=" + f_el.text.lstrip("="), sheet_name)
                if len(refs) == 1:
                    rsh, rcrd = refs[0]
                    dm = (donor_cells.get(rsh) or {}).get(rcrd.upper())
                    if dm and dm.get("v") is not None:
                        try:
                            return float(dm["v"])
                        except ValueError:
                            pass
        # Fallback to donor's cache on this consensus sheet
        dm_self = (donor_cells.get(sheet_name) or {}).get(house_ref)
        if dm_self and dm_self.get("v") is not None:
            try:
                return float(dm_self["v"])
            except ValueError:
                pass
        return None

    for tgt in diff_targets:
        diff_ref = str(tgt["diff_coord"]).upper()
        c_el = by_ref.get(diff_ref)
        if c_el is None:
            continue
        f_el = c_el.find(f"{{{sml}}}f")
        if f_el is None or not f_el.text:
            continue
        expr = "=" + f_el.text.lstrip("=")
        h_coord = tgt.get("house_coord")
        c_coord = tgt["cons_coord"]
        c_val = float(tgt["cons_val"])
        h_val = _resolve_house_val(str(h_coord).upper()) if h_coord else None

        # Also refresh house_col cache if it was newly written and missing <v>
        if h_coord and h_val is not None:
            hc_el = by_ref.get(str(h_coord).upper())
            if hc_el is not None and hc_el.find(f"{{{sml}}}f") is not None and not model_xlsx_hooks._cell_has_nonempty_cache(hc_el):
                model_xlsx_hooks._apply_cached_value(hc_el, None, repr(h_val))
                changed = True

        new_diff = (
            _eval_simple_diff_formula(expr, str(h_coord), str(c_coord), h_val, c_val)
            if h_coord
            else None
        )
        if new_diff is not None:
            model_xlsx_hooks._apply_cached_value(c_el, None, repr(new_diff))
            refreshed.append(diff_ref)
            changed = True
        else:
            # Never leave a stale pre-update diff cached value behind!
            v_el = c_el.find(f"{{{sml}}}v")
            if v_el is not None:
                c_el.remove(v_el)
                if "t" in c_el.attrib:
                    del c_el.attrib["t"]
                refreshed.append(diff_ref)
                changed = True

    if changed:
        payload[part] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
        tmp = xlsx_path.with_name(xlsx_path.name + ".consdiff.tmp")
        with zipfile.ZipFile(tmp, "w") as zout:
            for info in infos:
                zout.writestr(info, payload[info.filename], compress_type=info.compress_type)
        os.replace(tmp, xlsx_path)
    return sorted(set(refreshed))


_CELL_ROW_RE = re.compile(r"^\$?[A-Za-z]+\$?(\d+)$")


def _infer_sheet_header_share_basis(ws_ref: Any) -> str | None:
    hdr_parts: list[str] = []
    for rh in range(1, min(5, ws_ref.max_row + 1)):
        for ch in range(1, min(10, ws_ref.max_column + 1)):
            hv = ws_ref.cell(rh, ch).value
            if isinstance(hv, str) and hv.strip():
                hdr_parts.append(hv.strip())
    return _detect_explicit_share_basis_text(" ".join(hdr_parts))


def _infer_house_formula_share_basis(
    wb: openpyxl.Workbook,
    current_sheet: str,
    formula: Any,
) -> str | None:
    """Infer explicit EPS share basis ('ads' / 'ordinary') of a House formula target cell."""
    if not isinstance(formula, str):
        return None
    expr = formula.strip()
    if not expr.startswith("="):
        return None
    # Avoid falsely inheriting source basis if formula scales by an ADS/share ratio (* or /)
    expr_no_quotes = re.sub(r"'(?:''|[^'])*'", "", expr[1:])
    if "/" in expr_no_quotes or "*" in expr_no_quotes:
        return None
    refs = model_fingerprint.extract_formula_refs(expr, current_sheet)
    if not refs:
        return None
    sheet_by_lower = {s.lower(): s for s in wb.sheetnames}
    resolved: set[str] = set()
    for ref_sh, ref_coord in refs:
        actual_sh = ref_sh if ref_sh in wb.sheetnames else sheet_by_lower.get(ref_sh.lower())
        if not actual_sh:
            return None
        m_row = _CELL_ROW_RE.match(ref_coord.strip())
        if not m_row:
            return None
        r_num = int(m_row.group(1))
        ws_ref = wb[actual_sh]
        lbl_parts = [
            str(ws_ref.cell(r_num, c).value).strip()
            for c in range(1, min(4, ws_ref.max_column + 1))
            if isinstance(ws_ref.cell(r_num, c).value, str)
            and ws_ref.cell(r_num, c).value.strip()
            and not ws_ref.cell(r_num, c).value.strip().startswith("=")
        ]
        sb = _detect_explicit_share_basis_text(" ".join(lbl_parts))
        if sb is None:
            sb = _infer_sheet_header_share_basis(ws_ref)
        if sb not in ("ads", "ordinary"):
            return None
        resolved.add(sb)
    return next(iter(resolved)) if len(resolved) == 1 else None


def _infer_house_formula_eps_dilution(
    wb: openpyxl.Workbook,
    current_sheet: str,
    formula: Any,
) -> str | None:
    """Infer explicit EPS dilution ('basic' / 'diluted') of a House formula target cell."""
    if not isinstance(formula, str):
        return None
    expr = formula.strip()
    if not expr.startswith("="):
        return None
    expr_no_quotes = re.sub(r"'(?:''|[^'])*'", "", expr[1:])
    if "/" in expr_no_quotes or "*" in expr_no_quotes:
        return None
    refs = model_fingerprint.extract_formula_refs(expr, current_sheet)
    if not refs:
        return None
    sheet_by_lower = {s.lower(): s for s in wb.sheetnames}
    resolved: set[str] = set()
    for ref_sh, ref_coord in refs:
        actual_sh = ref_sh if ref_sh in wb.sheetnames else sheet_by_lower.get(ref_sh.lower())
        if not actual_sh:
            return None
        m_row = _CELL_ROW_RE.match(ref_coord.strip())
        if not m_row:
            return None
        r_num = int(m_row.group(1))
        ws_ref = wb[actual_sh]
        lbl_parts = [
            str(ws_ref.cell(r_num, c).value).strip()
            for c in range(1, min(4, ws_ref.max_column + 1))
            if isinstance(ws_ref.cell(r_num, c).value, str)
            and ws_ref.cell(r_num, c).value.strip()
            and not ws_ref.cell(r_num, c).value.strip().startswith("=")
        ]
        dil = _detect_eps_dilution(" ".join(lbl_parts))
        if dil not in ("basic", "diluted"):
            return None
        resolved.add(dil)
    return next(iter(resolved)) if len(resolved) == 1 else None


def _infer_workbook_model_share_basis(wb: openpyxl.Workbook) -> str | None:
    """Infer unique EPS share basis declared on Model sheets, or None if absent/mixed."""
    bases: set[str] = set()
    for sname in wb.sheetnames:
        if not sname.lower().startswith("model"):
            continue
        ws_m = wb[sname]
        hdr_sb = _infer_sheet_header_share_basis(ws_m)
        row_bases: set[str] = set()
        for r in range(1, ws_m.max_row + 1):
            lbl_parts = [
                str(ws_m.cell(r, c).value).strip()
                for c in range(1, min(4, ws_m.max_column + 1))
                if isinstance(ws_m.cell(r, c).value, str)
                and ws_m.cell(r, c).value.strip()
                and not ws_m.cell(r, c).value.strip().startswith("=")
            ]
            lbl = " ".join(lbl_parts)
            if lbl and _is_eps_metric("", lbl):
                rb = _detect_explicit_share_basis_text(lbl) or hdr_sb
                if rb in ("ads", "ordinary"):
                    row_bases.add(rb)
        if row_bases:
            bases.update(row_bases)
        elif hdr_sb in ("ads", "ordinary"):
            bases.add(hdr_sb)
    return next(iter(bases)) if len(bases) == 1 else None


def _format_eps_basis_mismatch_note(
    house_sb: str | None,
    cons_sb: str | None,
    *,
    from_model: bool = False,
) -> str:
    def _zh(sb: str | None) -> str:
        if sb == "ads":
            return "每 ADS"
        if sb == "ordinary":
            return "每股"
        return "口径未明"

    src_lbl = "本方模型" if from_model else "本方公式"
    return f"口径不同：{src_lbl}为{_zh(house_sb)}，外部预期为{_zh(cons_sb)}，差异留空"


def _find_workspace_root_for_model(mpath: Path) -> Path | None:
    """Locate the workspace root owning ``mpath`` (for modeling lock verification)."""
    for parent in mpath.parents:
        if (parent / ".agents" / "modeling-lock.json").exists():
            return parent
    if mpath.parent.name == "model":
        return mpath.parent.parent
    return None


def _find_basis_workspace_dir(mpath: Path, ticker: str) -> Path | None:
    """Locate workspace directory containing ``data/model_line_mapping_<TICKER>.json`` for ``mpath``."""
    ws_root = _find_workspace_root_for_model(mpath)
    if ws_root is not None:
        return ws_root
    tk = str(ticker or "").strip().upper()
    if tk:
        fname = f"model_line_mapping_{tk}.json"
        for parent in mpath.parents:
            if (parent / "data" / fname).is_file():
                return parent
    return None


def _basis_next_step_hint(model_basis_info: dict[str, Any]) -> str:
    sheet = str(model_basis_info.get("target_sheet") or "").strip()
    sheet_part = f' --sheet "{sheet}"' if sheet else " --sheet <工作表>"
    return f"请先运行 model_basis.py show 查看证据，再按证据用 model_basis.py declare{sheet_part} 声明"


def _basis_dim_matches(dim: str, m_v: Any, c_v: Any) -> bool:
    """Compare a reporting-basis dimension; currencies use unified ``model_basis.normalize_currency``."""
    if c_v is None or m_v is None:
        return True
    if dim == "currency":
        m_norm = model_basis_mod.normalize_currency(str(m_v), allow_unknown_iso3=True)
        c_norm = model_basis_mod.normalize_currency(str(c_v), allow_unknown_iso3=True)
        if m_norm is not None and c_norm is not None:
            return m_norm == c_norm
    return str(c_v).strip().upper() == str(m_v).strip().upper()


_REL_PERIOD_RE = re.compile(r"^([+-]?\d+)([qy])$", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


def _finite_number(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _fiscal_yq_for_date(year: int, month: int, fy_end_month: int) -> tuple[int, int]:
    fy_end = fy_end_month if 1 <= fy_end_month <= 12 else 12
    fy = year if month <= fy_end else (year + 1)
    offset = (month - fy_end - 1) % 12
    fq = offset // 3 + 1
    return fy, fq


def _parse_iso_ym(text: Any) -> tuple[int, int] | None:
    if not isinstance(text, str):
        return None
    m = _ISO_DATE_RE.search(text.strip())
    if not m:
        return None
    y, mo = int(m.group(1)), int(m.group(2))
    if 1900 <= y <= 2200 and 1 <= mo <= 12:
        return y, mo
    return None


def _resolve_estimate_period(
    raw_period: str,
    row: dict[str, Any],
    *,
    fy_end_month: int | None,
    anchor_end_ym: tuple[int, int] | None = None,
    fy_conflict_detail: str | None = None,
) -> tuple[str, bool, str | None]:
    """Resolve a period key to an absolute fiscal period label without guessing from fetch date.

    Returns ``(period_label, period_unverified, warning_msg)``.
    - Explicit absolute labels (e.g. ``4Q26E``, ``2026E``) pass through verified.
    - When ``fy_end_month`` is unresolved or ``fy_conflict_detail`` is set, relative keys are NOT
      mapped (even if ``period_end``/``endDate`` is present) and are flagged unverified.
    - Relative keys (``0q``, ``+1q``, ``0y``, ``+1y``) resolve deterministically from the row's
      explicit ``period_end``/``endDate``/``end_date`` (or an explicit absolute period field on
      the row, or an explicit ``0q``/``0y`` anchor ``period_end`` in the same table).
    - Relative keys lacking an explicit period end/label are preserved verbatim and flagged as
      unverified (missing evidence) rather than guessed from ``fetched_at``.
    """
    p = str(raw_period or "").strip()
    m = _REL_PERIOD_RE.fullmatch(p)
    if not m:
        return p, False, None
    if fy_end_month is None or fy_conflict_detail:
        reason = (
            f"relative period {p!r} cannot be mapped due to model_basis conflict ({fy_conflict_detail})"
            if fy_conflict_detail
            else f"relative period {p!r} cannot be mapped: fiscal_year_end_month unresolved"
        )
        return p, True, reason
    offset = int(m.group(1))
    unit = m.group(2).lower()

    for abs_k in ("fiscal_period", "period_label", "calendar_period"):
        abs_v = row.get(abs_k)
        if isinstance(abs_v, str) and abs_v.strip() and not _REL_PERIOD_RE.fullmatch(abs_v.strip()):
            return abs_v.strip(), False, None

    end_ym = _parse_iso_ym(row.get("period_end") or row.get("endDate") or row.get("end_date"))
    if end_ym is not None:
        fy, fq = _fiscal_yq_for_date(end_ym[0], end_ym[1], fy_end_month)
        return (f"{fq}Q{fy % 100:02d}E" if unit == "q" else f"{fy}E"), False, None

    if anchor_end_ym is not None:
        base_fy, base_fq = _fiscal_yq_for_date(anchor_end_ym[0], anchor_end_ym[1], fy_end_month)
        if unit == "q":
            total_q = (base_fy * 4 + (base_fq - 1)) + offset
            fy, q0 = divmod(total_q, 4)
            return f"{q0 + 1}Q{fy % 100:02d}E", False, None
        return f"{base_fy + offset}E", False, None

    return (
        p,
        True,
        f"relative period {p!r} lacks explicit period_end/endDate; fiscal period alignment unverified",
    )


def _table_zero_anchor_ym(rows: list[tuple[str, dict[str, Any]]], unit: str) -> tuple[int, int] | None:
    target_key = f"0{unit.lower()}"
    for raw_p, row in rows:
        if str(raw_p).strip().lower() == target_key:
            ym = _parse_iso_ym(row.get("period_end") or row.get("endDate") or row.get("end_date"))
            if ym is not None:
                return ym
    return None


def _iter_estimate_rows(table: Any) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    if isinstance(table, dict):
        if "error" in table and len(table) <= 2:
            return []
        for k, v in table.items():
            if str(k) == "error" or not isinstance(v, dict):
                continue
            out.append((str(k), v))
    elif isinstance(table, list):
        for v in table:
            if not isinstance(v, dict):
                continue
            pk = v.get("period") or v.get("index") or v.get("fiscal_period") or ""
            if pk:
                out.append((str(pk), v))
    return out


def _align_monetary_scale(
    item_obj: dict[str, Any],
    c_basis: dict[str, Any],
    mkey: str,
    cat: str,
    cons_raw: float,
    model_basis: dict[str, Any],
    *,
    house_val: float | None = None,
) -> tuple[float, float, list[str]]:
    """Shared monetary unit-scale alignment used by both ``write-snapshot`` and ``diff``.

    Scale comes strictly from explicit file/row declarations (``unit_scale``, ``unit``,
    ``unit_text``, ``scale``; row-level overrides top-level ``basis``). Any monetary item
    without an explicit declaration keeps its raw value and emits a missing-evidence warning.
    """
    _ = house_val
    warns: list[str] = []
    if not _is_monetary_amount_metric(mkey, cat):
        return cons_raw, 1.0, warns

    row_b: dict[str, Any] = {}
    if isinstance(item_obj.get("basis"), dict):
        row_b.update(item_obj["basis"])
    for dim_k in ("unit_scale", "unit", "unit_text", "scale"):
        if item_obj.get(dim_k) is not None:
            row_b[dim_k] = item_obj[dim_k]

    m_scale_raw = model_basis.get("unit_scale")
    m_scale: float | None = float(m_scale_raw) if m_scale_raw is not None else None
    row_has_scale = any(row_b.get(k) is not None for k in ("unit_scale", "unit", "unit_text", "scale"))
    scale_src = row_b if row_has_scale else c_basis
    c_sc, c_sc_exp = _parse_consensus_unit_scale(
        scale_src.get("unit_scale"),
        scale_src.get("unit") or scale_src.get("unit_text") or scale_src.get("scale"),
    )
    if c_sc_exp:
        if c_sc is None:
            warns.append(
                f"unit_scale unrecognized: consensus={scale_src.get('unit_scale') or scale_src.get('unit') or scale_src.get('unit_text')!r}"
            )
            return cons_raw, 1.0, warns
        if m_scale is None:
            b_status = str(model_basis.get("basis_status") or "unknown")
            b_detail = str(model_basis.get("basis_detail") or "").strip()
            hint = _basis_next_step_hint(model_basis)
            if b_status == "conflict":
                warns.append(f"unit_scale conflict: {b_detail}；{hint}")
            else:
                reason = b_detail or f"model unit_text missing/unrecognized ({model_basis.get('unit_text')!r})"
                warns.append(f"unit_scale incomparable: {reason} (consensus scale={c_sc:g})；{hint}")
            return cons_raw, 1.0, warns
        scale_factor = c_sc / m_scale
        return cons_raw * scale_factor, scale_factor, warns

    warns.append(
        "unit_scale undeclared: monetary estimate item lacks explicit unit_scale/unit/unit_text declaration"
    )
    return cons_raw, 1.0, warns


def _select_target_model_sheet(fp: dict[str, Any], ticker: str | None) -> str | None:
    """Shared target Model worksheet selector used by both ``write-snapshot`` and ``diff``."""
    tk = str(ticker or "").strip().upper()
    entries = fp.get("sheet_order") or []
    if tk:
        for s_entry in entries:
            name = str(s_entry.get("name") or "")
            tag = s_entry.get("company_tag")
            if name.lower().startswith("model") and tag is not None and str(tag).strip().upper() == tk:
                return name
        for s_entry in entries:
            name = str(s_entry.get("name") or "")
            tag = s_entry.get("company_tag")
            if name.lower().startswith("model") and tag is None:
                return name
    for s_entry in entries:
        name = str(s_entry.get("name") or "")
        if name.lower().startswith("model"):
            return name
    return None


def _evaluate_consensus_item_alignment(
    item: dict[str, Any],
    *,
    c_basis: dict[str, Any],
    model_basis: dict[str, Any],
    house_map: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    """Unified per-item validation & alignment shared by ``write-snapshot`` and ``diff``."""
    period = str(item.get("period") or "").strip()
    metric_lbl = str(item.get("metric") or item.get("label") or "").strip()
    segment_lbl = str(item.get("segment") or "").strip() or None
    mkey = _normalize_metric_key(metric_lbl, segment=segment_lbl)
    cons_raw_f = float(item["consensus"])
    cat = _metric_category(mkey, item.get("category"))
    is_eps = _is_eps_metric(mkey, metric_lbl)
    row_unit, eps_sb = _format_item_unit(mkey, cat, metric_lbl, item, c_basis, model_basis)
    eps_unit_zh = "每 ADS" if eps_sb == "ads" else ("每股" if eps_sb == "ordinary" else None)
    display_metric = (
        f"{segment_lbl} {metric_lbl}"
        if (segment_lbl and segment_lbl.lower() not in metric_lbl.lower())
        else metric_lbl
    )
    if is_eps and eps_unit_zh:
        display_metric = _format_eps_metric_with_unit(display_metric, eps_unit_zh)

    p_up = period.upper()
    p_parsed = model_fingerprint.parse_period_header(period) or {}
    p_norm = str(p_parsed.get("normalized") or p_up).upper()
    p_kind = str(p_parsed.get("kind") or ("quarter" if "Q" in p_up else "annual"))

    # Period verification: must be a verified absolute fiscal period matching a model column
    period_warns: list[str] = []
    if item.get("_period_unverified"):
        period_warns.append(
            str(
                item.get("_period_warning")
                or f"relative period {period!r} lacks explicit period_end/endDate; period alignment unverified"
            )
        )
    elif p_parsed.get("kind") not in ("annual", "quarter"):
        period_warns.append(f"period {period!r} is not a recognized absolute fiscal period")
    else:
        model_periods: set[str] = set(model_basis.get("model_periods") or ())
        if p_up not in model_periods and p_norm not in model_periods:
            period_warns.append(
                f"period {period!r} does not match any period column on model sheet {model_basis.get('target_sheet')!r}"
            )

    eps_dilution: str | None = _detect_eps_dilution(metric_lbl, item, c_basis) if is_eps else None
    eps_matched_exact_row = False
    eps_dimension_warnings: list[str] = []
    h_entry: dict[str, Any] | None = None
    if is_eps:
        if eps_dilution not in ("basic", "diluted"):
            if eps_dilution == "both":
                eps_dimension_warnings.append(
                    f"eps dilution basis ambiguous ('both') for {period} ({metric_lbl!r}): single basic or diluted basis required"
                )
            else:
                eps_dimension_warnings.append(
                    f"eps dilution basis unspecified for {period} ({metric_lbl!r}): basic/diluted required"
                )
        if eps_sb not in ("ads", "ordinary"):
            eps_dimension_warnings.append(
                f"eps share basis unspecified for {period} ({metric_lbl!r}): ordinary/ads required"
            )
        if not eps_dimension_warnings and not period_warns:
            eps_lookup_key = f"basic_eps_{eps_sb}" if eps_dilution == "basic" else f"diluted_eps_{eps_sb}"
            h_entry = house_map.get((p_up, eps_lookup_key)) or house_map.get((p_norm, eps_lookup_key))
        eps_matched_exact_row = h_entry is not None
    elif not period_warns:
        h_entry = house_map.get((p_up, mkey)) or house_map.get((p_norm, mkey))

    house_val = (
        float(item["house"])
        if item.get("house") is not None
        else (h_entry["value"] if h_entry else None)
    )
    house_cell = f"{h_entry['sheet']}!{h_entry['cell']}" if h_entry else None
    house_margin = (
        item.get("house_margin")
        if item.get("house_margin") is not None
        else (h_entry.get("margin") if h_entry else None)
    )

    # 5-dimension basis check + monetary unit-scale check
    item_for_basis = dict(item)
    if is_eps and eps_sb and item_for_basis.get("share_basis") is None:
        item_for_basis["share_basis"] = eps_sb
    item_b = dict(c_basis)
    if isinstance(item_for_basis.get("basis"), dict):
        item_b.update(item_for_basis["basis"])
    for dim_k in (
        "fiscal_year_end_month",
        "currency",
        "accounting_basis",
        "share_basis",
        "reflects_latest_earnings",
        "unit_scale",
        "unit",
        "unit_text",
        "scale",
    ):
        if item_for_basis.get(dim_k) is not None:
            item_b[dim_k] = item_for_basis[dim_k]

    item_warns: list[str] = list(period_warns)
    for dim, m_v in (
        ("fiscal_year_end_month", model_basis.get("fiscal_year_end_month")),
        ("currency", model_basis.get("currency")),
        ("accounting_basis", model_basis.get("accounting_basis")),
        ("share_basis", model_basis.get("share_basis")),
    ):
        c_v = item_b.get(dim)
        if not _basis_dim_matches(dim, m_v, c_v):
            item_warns.append(f"{dim} mismatch: model={m_v!r} vs consensus={c_v!r}")
    if item_b.get("reflects_latest_earnings") is False:
        item_warns.append("consensus snapshot does not yet reflect the latest earnings release")

    cons_aligned, scale_factor, scale_warns = _align_monetary_scale(
        item_for_basis, c_basis, mkey, cat, cons_raw_f, model_basis, house_val=house_val
    )
    item_warns.extend(scale_warns)
    if model_basis.get("basis_status") == "conflict" and not any("conflict" in w for w in item_warns):
        b_detail = str(model_basis.get("basis_detail") or "declared model basis conflicts with header").strip()
        item_warns.append(f"model_basis conflict: {b_detail}；{_basis_next_step_hint(model_basis)}")

    if is_eps:
        if eps_dimension_warnings:
            item_warns.extend(eps_dimension_warnings)
        elif eps_sb in ("ads", "ordinary"):
            if eps_matched_exact_row:
                item_warns = [w for w in item_warns if not w.startswith("share_basis mismatch")]
            elif item.get("house") is not None:
                item_sb_explicit = bool(
                    item.get("share_basis")
                    or (isinstance(item.get("basis"), dict) and item["basis"].get("share_basis"))
                    or _detect_explicit_share_basis_text(
                        str(item.get("unit") or item.get("unit_text") or metric_lbl)
                    )
                )
                if item_sb_explicit:
                    item_warns = [w for w in item_warns if not w.startswith("share_basis mismatch")]
            elif not period_warns:
                dil_desc = eps_dilution or "unspecified"
                item_warns.append(
                    f"eps basis missing in workbook: no matching ({dil_desc}, {eps_sb}) EPS row for {period}"
                )
        else:
            item_warns.append(f"eps share basis unspecified for {period}")

    return {
        "period": period,
        "p_up": p_up,
        "p_norm": p_norm,
        "p_kind": p_kind,
        "metric_lbl": metric_lbl,
        "segment_lbl": segment_lbl,
        "display_metric": display_metric,
        "mkey": mkey,
        "cat": cat,
        "is_eps": is_eps,
        "row_unit": row_unit,
        "eps_sb": eps_sb,
        "eps_dilution": eps_dilution,
        "h_entry": h_entry,
        "house_val": house_val,
        "house_cell": house_cell,
        "house_margin": house_margin,
        "cons_raw": cons_raw_f,
        "cons_aligned": cons_aligned,
        "scale_factor": scale_factor,
        "basis_aligned": len(item_warns) == 0,
        "basis_warnings": item_warns,
    }


def _normalize_consensus_payload(
    raw_data: dict[str, Any] | None,
    *,
    fy_end_month: int | None = 12,
    fy_conflict_detail: str | None = None,
) -> tuple[dict[str, Any], str | None, str | None]:
    """Normalize canonical ``items``/``estimates`` lists and structured estimate-table snapshots.

    Accepts either top-level ``items``/``estimates``, or structured ``revenue_estimate(s)`` /
    ``earnings_estimate(s)`` tables (optionally nested inside a ``data`` envelope).
    Returns ``(normalized_payload, empty_reason, empty_detail)`` where ``empty_reason`` is
    ``None`` when usable items exist, or ``"source_error"`` / ``"source_empty"`` when the
    provided source payload yielded zero usable estimate items.
    """
    if not isinstance(raw_data, dict):
        return {}, "source_empty", "一致预期输入内容为空"

    inner = raw_data
    has_direct_fields = any(
        k in raw_data
        for k in (
            "items",
            "estimates",
            "revenue_estimate",
            "revenue_estimates",
            "earnings_estimate",
            "earnings_estimates",
        )
    )
    if not has_direct_fields and isinstance(raw_data.get("data"), dict):
        inner = raw_data["data"]

    meta = inner.get("_meta") if isinstance(inner.get("_meta"), dict) else (
        raw_data.get("_meta") if isinstance(raw_data.get("_meta"), dict) else {}
    )
    src_label = str(
        inner.get("source_type")
        or inner.get("source")
        or raw_data.get("source_type")
        or raw_data.get("source")
        or meta.get("source")
        or "Market Consensus"
    ).strip()
    as_of = (
        inner.get("as_of_date")
        or inner.get("fetched_at")
        or raw_data.get("as_of_date")
        or raw_data.get("fetched_at")
        or meta.get("fetched_at")
    )

    direct_items = inner.get("items") or inner.get("estimates")
    if isinstance(direct_items, list) and len(direct_items) > 0:
        norm_direct: list[dict[str, Any]] = []
        for raw_item in direct_items:
            if not isinstance(raw_item, dict):
                continue
            item_copy = dict(raw_item)
            raw_p = str(item_copy.get("period") or "").strip()
            resolved_p, p_unverified, p_warn = _resolve_estimate_period(
                raw_p,
                item_copy,
                fy_end_month=fy_end_month,
                fy_conflict_detail=fy_conflict_detail,
            )
            item_copy["period"] = resolved_p
            if p_unverified:
                item_copy["_period_unverified"] = True
                if p_warn:
                    item_copy["_period_warning"] = p_warn
            norm_direct.append(item_copy)
        if norm_direct:
            merged = dict(inner)
            merged["items"] = norm_direct
            merged.setdefault("source_type", src_label)
            if as_of and not merged.get("as_of_date") and not merged.get("fetched_at"):
                merged["as_of_date"] = as_of
            if isinstance(raw_data.get("basis"), dict) and not isinstance(merged.get("basis"), dict):
                merged["basis"] = dict(raw_data["basis"])
            return merged, None, None

    # Convert structured revenue_estimate(s) / earnings_estimate(s) tables into canonical items
    c_basis = dict(inner.get("basis") or raw_data.get("basis") or {})
    default_currency = c_basis.get("currency") or inner.get("currency") or raw_data.get("currency")
    extracted: list[dict[str, Any]] = []

    rev_tbl = inner.get("revenue_estimate")
    if not rev_tbl:
        rev_tbl = inner.get("revenue_estimates")
    rev_rows = _iter_estimate_rows(rev_tbl)
    rev_q_anchor = _table_zero_anchor_ym(rev_rows, "q")
    rev_y_anchor = _table_zero_anchor_ym(rev_rows, "y")
    for raw_p, row in rev_rows:
        avg_val = None
        for vk in ("avg", "mean", "consensus", "estimate", "value"):
            avg_val = _finite_number(row.get(vk))
            if avg_val is not None:
                break
        if avg_val is None:
            continue
        m_rel = _REL_PERIOD_RE.fullmatch(str(raw_p or "").strip())
        tbl_anchor = (
            (rev_q_anchor if m_rel.group(2).lower() == "q" else rev_y_anchor)
            if m_rel
            else None
        )
        period, p_unverified, p_warn = _resolve_estimate_period(
            raw_p,
            row,
            fy_end_month=fy_end_month,
            anchor_end_ym=tbl_anchor,
            fy_conflict_detail=fy_conflict_detail,
        )
        item_obj: dict[str, Any] = {
            "period": period,
            "metric": "Total Revenue",
            "consensus": avg_val,
            "category": "revenue",
            "source_type": src_label,
        }
        if p_unverified:
            item_obj["_period_unverified"] = True
            if p_warn:
                item_obj["_period_warning"] = p_warn
        row_curr = row.get("currency") or default_currency
        if row_curr:
            item_obj["currency"] = str(row_curr).strip()
        if isinstance(row.get("basis"), dict):
            item_obj["basis"] = dict(row["basis"])
        for extra_k in ("low", "high", "numberOfAnalysts", "unit_scale", "unit", "unit_text", "scale", "rationale"):
            if row.get(extra_k) is not None and extra_k not in item_obj:
                item_obj[extra_k] = row[extra_k]
        extracted.append(item_obj)

    eps_tbl = inner.get("earnings_estimate")
    if not eps_tbl:
        eps_tbl = inner.get("earnings_estimates")
    eps_rows = _iter_estimate_rows(eps_tbl)
    eps_q_anchor = _table_zero_anchor_ym(eps_rows, "q")
    eps_y_anchor = _table_zero_anchor_ym(eps_rows, "y")
    for raw_p, row in eps_rows:
        avg_val = None
        for vk in ("avg", "mean", "consensus", "estimate", "value"):
            avg_val = _finite_number(row.get(vk))
            if avg_val is not None:
                break
        if avg_val is None:
            continue
        m_rel = _REL_PERIOD_RE.fullmatch(str(raw_p or "").strip())
        tbl_anchor = (
            (eps_q_anchor if m_rel.group(2).lower() == "q" else eps_y_anchor)
            if m_rel
            else None
        )
        period, p_unverified, p_warn = _resolve_estimate_period(
            raw_p,
            row,
            fy_end_month=fy_end_month,
            anchor_end_ym=tbl_anchor,
            fy_conflict_detail=fy_conflict_detail,
        )
        # Never assume Diluted EPS when dilution/eps_type is undeclared; preserve basic cleanly
        declared_dil = _detect_eps_dilution("", row, c_basis)
        if declared_dil == "basic":
            eps_metric_lbl = "Basic EPS"
        elif declared_dil == "diluted":
            eps_metric_lbl = "Diluted EPS"
        else:
            eps_metric_lbl = "EPS"
        item_obj = {
            "period": period,
            "metric": eps_metric_lbl,
            "consensus": avg_val,
            "category": "profit_eps",
            "source_type": src_label,
        }
        if p_unverified:
            item_obj["_period_unverified"] = True
            if p_warn:
                item_obj["_period_warning"] = p_warn
        row_curr = row.get("currency") or default_currency
        if row_curr:
            item_obj["currency"] = str(row_curr).strip()
        if isinstance(row.get("basis"), dict):
            item_obj["basis"] = dict(row["basis"])
        for extra_k in ("low", "high", "numberOfAnalysts", "share_basis", "dilution", "eps_type", "unit", "unit_text", "rationale"):
            if row.get(extra_k) is not None and extra_k not in item_obj:
                item_obj[extra_k] = row[extra_k]
        extracted.append(item_obj)

    if extracted:
        norm = dict(inner)
        norm["items"] = extracted
        norm.setdefault("source_type", src_label)
        if as_of and not norm.get("as_of_date"):
            norm["as_of_date"] = as_of
        if c_basis:
            norm["basis"] = c_basis
        return norm, None, None

    # No usable estimate items found in provided payload -> diagnose source_error vs source_empty
    errors: list[str] = []
    for cand_err in (raw_data.get("error"), inner.get("error")):
        if isinstance(cand_err, str) and cand_err.strip():
            errors.append(cand_err.strip())
    for tbl_name in ("revenue_estimate", "revenue_estimates", "earnings_estimate", "earnings_estimates"):
        tbl_val = inner.get(tbl_name)
        if isinstance(tbl_val, dict) and isinstance(tbl_val.get("error"), str) and tbl_val["error"].strip():
            errors.append(f"{tbl_name}: {tbl_val['error'].strip()}")
    fs = inner.get("field_status") if isinstance(inner.get("field_status"), dict) else (
        raw_data.get("field_status") if isinstance(raw_data.get("field_status"), dict) else {}
    )
    fs_keys = ("revenue_estimate", "earnings_estimate", "revenue_estimates", "earnings_estimates")
    fs_parts = [f"{k}={fs[k]}" for k in fs_keys if k in fs]
    is_err = (
        raw_data.get("ok") is False
        or inner.get("ok") is False
        or bool(errors)
        or any(str(fs.get(k) or "").lower() == "error" for k in fs_keys)
    )
    if is_err:
        err_txt = "; ".join(dict.fromkeys(errors)) if errors else (", ".join(fs_parts) or "source error")
        return {}, "source_error", f"来源：{src_label}；{err_txt}"
    detail_parts = [f"来源：{src_label}"]
    if fs_parts:
        detail_parts.append(", ".join(fs_parts))
    else:
        detail_parts.append("有效预测项为 0")
    return {}, "source_empty", "；".join(detail_parts)


def write_consensus_snapshot(
    *,
    model_path: str | Path,
    consensus_data: dict[str, Any],
    ticker: str | None = None,
    sheet_name: str = "vs Consensus",
    coord_map_path: str | Path | None = None,
    run_id: str | None = None,
    skip_recalc: bool = False,
    recalc_timeout: int = 120,
    recalc_mod_override: Any = None,
) -> dict[str, Any]:
    """Write external consensus reference figures ONLY into the isolated snapshot sheet/zone.

    - Auto-detects actual column order on an existing consensus sheet and verifies writable columns
      contain no formulas; if layout cannot be safely recognized, appends a new isolated reference
      zone below existing content without overwriting any existing House formulas.
    - Never edits any cell on House model/valuation/summary sheets.
    - Preserves all pre-existing OOXML cached values ``<v>`` and ``<calcPr>``, while refreshing
      cached values of diff formula cells affected by the updated snapshot.
    """
    mpath = Path(model_path).expanduser().resolve()
    if not mpath.is_file():
        raise FileNotFoundError(f"model workbook not found: {mpath}")
    if _is_house_sheet(sheet_name):
        raise ValueError(
            f"Refusing to write consensus snapshot into non-consensus sheet {sheet_name!r}; "
            "snapshots must reside in an isolated consensus sheet/zone."
        )

    snap_ticker = str(ticker or "").strip()
    if not snap_ticker and isinstance(consensus_data, dict):
        snap_ticker = str(
            consensus_data.get("ticker")
            or (consensus_data.get("data") or {}).get("ticker")
            or (consensus_data.get("_meta") or {}).get("ticker")
            or ""
        ).strip()
    house_map_snap, model_basis_snap = _extract_house_values_from_model(mpath, snap_ticker)
    model_basis_snap.pop("sheet_rationales", None)
    snap_conflict = model_basis_snap.get("basis_status") == "conflict"
    snap_fy_raw = model_basis_snap.get("fiscal_year_end_month")
    # Only a fiscal-year conflict leaves the year-end unresolved; a unit or currency conflict keeps period mapping.
    snap_fy_end: int | None = (
        int(snap_fy_raw) if snap_fy_raw is not None else (None if snap_conflict else 12)
    )
    snap_conflict_detail = (
        str(model_basis_snap.get("basis_detail") or "model_basis conflict").strip()
        if snap_conflict and snap_fy_end is None
        else None
    )

    if isinstance(consensus_data, dict):
        norm_tmp, _, _ = _normalize_consensus_payload(
            consensus_data,
            fy_end_month=snap_fy_end,
            fy_conflict_detail=snap_conflict_detail,
        )
        if norm_tmp:
            consensus_data = norm_tmp
    raw_snap_items = list(consensus_data.get("items") or consensus_data.get("estimates") or [])
    skipped_items: list[dict[str, Any]] = []
    if snap_conflict:
        items: list[dict[str, Any]] = []
        for it in raw_snap_items:
            if isinstance(it, dict) and it.get("_period_unverified"):
                skipped_items.append(
                    {
                        "period": str(it.get("period") or "").strip(),
                        "metric": str(it.get("metric") or it.get("label") or "").strip(),
                        "status": "missing_evidence",
                        "reason": str(
                            it.get("_period_warning")
                            or snap_conflict_detail
                            or "model_basis conflict"
                        ),
                    }
                )
            else:
                items.append(it)
    else:
        items = raw_snap_items

    pre_model_sha = model_fingerprint.file_sha256(mpath)
    if snap_conflict and skipped_items and not items:
        return {
            "status": "missing_evidence",
            "model_path": str(mpath),
            "model_sha256": pre_model_sha,
            "sheet": sheet_name,
            "layout_mode": "skipped",
            "consensus_snapshot_cells": {},
            "touched_cells": {},
            "refreshed_diff_cells": [],
            "recalc_status": "skipped",
            "recalc_result": {"status": "skipped", "engine": "libreoffice", "written": False},
            "written_count": 0,
            "skipped_items": skipped_items,
            "receipt_path": None,
        }

    source_type = str(consensus_data.get("source_type") or consensus_data.get("source") or "Market Consensus")
    as_of_date = str(
        consensus_data.get("as_of_date")
        or consensus_data.get("fetched_at")
        or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    )[:10]

    cp_obj: Path | None = Path(coord_map_path).expanduser().resolve() if coord_map_path is not None else None
    pre_cm_sha = model_fingerprint.file_sha256(cp_obj) if (cp_obj is not None and cp_obj.is_file()) else None

    with tempfile.TemporaryDirectory(prefix="consensus_snap_") as tmp:
        donor_copy = Path(tmp) / "donor.xlsx"
        editing_copy = Path(tmp) / "editing.xlsx"
        shutil.copyfile(mpath, donor_copy)
        shutil.copyfile(mpath, editing_copy)

        wb = openpyxl.load_workbook(editing_copy, data_only=False)
        written_coords: list[str] = []
        touched_coords: list[str] = []
        touched_formula_coords: list[str] = []
        diff_targets: list[dict[str, Any]] = []
        layout_mode = "existing_table"
        try:
            target_sh = _find_consensus_sheet(wb, sheet_name)
            headers = [
                "Period",
                "Metric",
                "House",
                "Consensus Snapshot",
                "Diff %",
                "Source Type",
                "As-Of Date",
                "Rationale",
            ]
            def _open_isolated_block() -> dict[str, Any]:
                banner_r = max(ws.max_row, 1) + 2
                hdr_r = banner_r + 1
                banner_c = ws.cell(banner_r, 1, "Consensus Snapshot (Isolated Reference Zone)")
                model_style.apply_cell_style(banner_c, "section_report")
                touched_coords.append(f"A{banner_r}")
                for idx, h in enumerate(headers, start=1):
                    c = ws.cell(hdr_r, idx, h)
                    model_style.apply_cell_style(c, "header")
                    c.alignment = openpyxl.styles.Alignment(
                        horizontal="left" if idx in (1, 2, 6, 7, 8) else "right", vertical="center"
                    )
                    touched_coords.append(f"{get_column_letter(idx)}{hdr_r}")
                return {
                    "header_row": hdr_r,
                    "data_start_row": hdr_r + 1,
                    "data_end_row": hdr_r,
                    "period_col": 1,
                    "metric_col": 2,
                    "house_col": 3,
                    "consensus_col": 4,
                    "diff_col": 5,
                    "source_col": 6,
                    "date_col": 7,
                    "rationale_col": 8,
                }

            if target_sh is None:
                ws = wb.create_sheet(sheet_name)
                target_sh = sheet_name
                layout_mode = "new_sheet"
                for idx, h in enumerate(headers, start=1):
                    c = ws.cell(1, idx, h)
                    model_style.apply_cell_style(c, "header")
                    c.alignment = openpyxl.styles.Alignment(
                        horizontal="left" if idx in (1, 2, 6, 7, 8) else "right", vertical="center"
                    )
                    touched_coords.append(f"{get_column_letter(idx)}1")
                model_style.set_freeze_panes(ws, freeze_cell="C2")
                layout = {
                    "header_row": 1,
                    "data_start_row": 2,
                    "data_end_row": 1,
                    "period_col": 1,
                    "metric_col": 2,
                    "house_col": 3,
                    "consensus_col": 4,
                    "diff_col": 5,
                    "source_col": 6,
                    "date_col": 7,
                    "rationale_col": 8,
                }
            else:
                ws = wb[target_sh]
                detected = _detect_consensus_table_layouts(ws)
                if detected:
                    # Prefer the last isolated reference block as append target, while indexing ALL detected tables
                    layout = detected[-1]
                    layout_mode = "existing_table"
                else:
                    # Unrecognizable or formula-colliding layout -> create brand-new isolated zone below!
                    layout_mode = "isolated_block"
                    layout = _open_isolated_block()
                    detected = [layout]

            def _layout_cols(lay: dict[str, Any]) -> tuple[int, int, int | None, int, int | None, int | None, int | None, int | None]:
                return (
                    int(lay["period_col"]),
                    int(lay["metric_col"]),
                    lay.get("house_col"),
                    int(lay["consensus_col"]),
                    lay.get("diff_col"),
                    lay.get("source_col"),
                    lay.get("date_col"),
                    lay.get("rationale_col"),
                )

            def _row_conflicts_for_append(r_cand: int, lay: dict[str, Any]) -> bool:
                """Check ALL planned write positions & table span on ``r_cand`` before appending (Codex R2 #2)."""
                cols_in_lay = [
                    int(lay[k])
                    for k in ("period_col", "metric_col", "house_col", "consensus_col", "diff_col", "source_col", "date_col", "rationale_col")
                    if lay.get(k) is not None
                ]
                if not cols_in_lay:
                    return True
                for c_idx in range(min(cols_in_lay), max(cols_in_lay) + 1):
                    if ws.cell(r_cand, c_idx).value is not None:
                        return True
                return False

            def _existing_row_has_formula_conflict(r_exist: int, lay: dict[str, Any], item_obj: dict[str, Any]) -> bool:
                check_cols = [int(lay["consensus_col"])]
                for opt_k in ("source_col", "date_col"):
                    if lay.get(opt_k) is not None:
                        check_cols.append(int(lay[opt_k]))
                if lay.get("rationale_col") is not None and item_obj.get("rationale") is not None:
                    check_cols.append(int(lay["rationale_col"]))
                for c_idx in check_cols:
                    val = ws.cell(r_exist, c_idx).value
                    if isinstance(val, str) and val.strip().startswith("="):
                        return True
                return False

            all_layouts = detected if layout_mode == "existing_table" else [layout]
            c_basis = consensus_data.get("basis") if isinstance(consensus_data.get("basis"), dict) else {}
            model_eps_sb = _infer_workbook_model_share_basis(wb)

            # Build existing (period, metric_key) -> (layout, row_index) lookup across ALL detected tables
            # so repeated snapshot writes update existing rows in place even after an isolated block was opened.
            row_lookup: dict[tuple[str, str], tuple[dict[str, Any], int]] = {}
            next_row = int(layout["data_end_row"]) + 1
            for lay in all_layouts:
                lp_col = int(lay["period_col"])
                lm_col = int(lay["metric_col"])
                lh_col = lay.get("house_col")
                for r in range(int(lay["data_start_row"]), int(lay["data_end_row"]) + 1):
                    p_val = str(ws.cell(r, lp_col).value or "").strip()
                    m_val = str(ws.cell(r, lm_col).value or "").strip()
                    if p_val and m_val:
                        rk = _consensus_metric_key(m_val)
                        if "::" not in rk and _is_eps_metric(rk, m_val) and lh_col is not None:
                            row_house_sb = _infer_house_formula_share_basis(
                                wb, target_sh, ws.cell(r, int(lh_col)).value
                            )
                            if row_house_sb in ("ads", "ordinary"):
                                rk = f"{rk}::{row_house_sb}"
                        row_lookup[(p_val.upper(), rk)] = (lay, r)

            # Pre-validate append rows: if any prospective append row collides with existing formulas/content
            # (e.g. a summary row right below the table carrying House/Diff formulas), open an isolated zone!
            isolated_layout: dict[str, Any] | None = None
            isolated_next_row = 0
            isolated_lookup: dict[tuple[str, str], int] = {}

            def _ensure_isolated_append() -> dict[str, Any]:
                nonlocal isolated_layout, isolated_next_row, layout_mode
                if isolated_layout is None:
                    isolated_layout = _open_isolated_block()
                    isolated_next_row = int(isolated_layout["data_start_row"])
                    layout_mode = "isolated_block"
                return isolated_layout

            for item in items:
                period = str(item.get("period") or "").strip()
                metric_label = str(item.get("metric") or item.get("label") or "").strip()
                segment_label = str(item.get("segment") or "").strip() or None
                cons_val = item.get("consensus")
                if not period or not metric_label or cons_val is None:
                    continue
                eval_res = _evaluate_consensus_item_alignment(
                    item,
                    c_basis=c_basis,
                    model_basis=model_basis_snap,
                    house_map=house_map_snap,
                )
                display_metric = eval_res["display_metric"]
                is_eps_item = bool(eval_res["is_eps"])
                eps_sb = eval_res["eps_sb"]
                eps_dilution = eval_res["eps_dilution"]
                item_missing_evidence = not eval_res["basis_aligned"]
                item_warns = eval_res["basis_warnings"]
                lookup_mkey = _consensus_metric_key(display_metric, segment=segment_label, share_basis=eps_sb)
                # Never fall back from a basis-qualified EPS key (::ads / ::ordinary) to an unlabeled row.
                found_entry = row_lookup.get((period.upper(), lookup_mkey))
                active_lay = found_entry[0] if found_entry is not None else layout
                row_idx: int | None = found_entry[1] if found_entry is not None else None
                use_isolated = False

                if row_idx is not None and _existing_row_has_formula_conflict(row_idx, active_lay, item):
                    use_isolated = True
                    row_idx = None
                elif row_idx is None:
                    if isolated_layout is not None or (
                        layout_mode == "existing_table" and _row_conflicts_for_append(next_row, layout)
                    ):
                        use_isolated = True

                if use_isolated:
                    active_lay = _ensure_isolated_append()
                    row_idx = isolated_lookup.get((period.upper(), lookup_mkey))

                ap_col, am_col, ah_col, ac_col, ad_col, as_col, adt_col, arat_col = _layout_cols(active_lay)
                is_new_row = False
                eps_mismatch_note: str | None = None
                if item_missing_evidence:
                    if any("conflict" in w for w in item_warns):
                        eps_mismatch_note = (
                            f"口径冲突：{model_basis_snap.get('basis_detail') or item_warns[0]}"
                            f"（{_basis_next_step_hint(model_basis_snap)}）"
                        )
                    elif any("unit_scale" in w for w in item_warns):
                        if model_basis_snap.get("basis_status") == "unknown":
                            eps_mismatch_note = (
                                f"口径不同：模型单位未明，保留原值待核实（{_basis_next_step_hint(model_basis_snap)}）"
                            )
                        else:
                            eps_mismatch_note = "口径不同：金额量级未对齐，保留原值待核实"
                    elif any("period" in w for w in item_warns):
                        eps_mismatch_note = "口径不同：期间无法对齐模型列，待核实"
                    elif any("dilution" in w for w in item_warns):
                        eps_mismatch_note = "口径不同：EPS 稀释口径未声明，待核实"
                    else:
                        eps_mismatch_note = f"口径不同：{item_warns[0]}"
                if row_idx is None:
                    is_new_row = True
                    if use_isolated:
                        row_idx = isolated_next_row
                        isolated_next_row += 1
                    else:
                        row_idx = next_row
                        next_row += 1
                    ws.cell(row_idx, ap_col, period)
                    ws.cell(row_idx, am_col, display_metric)
                    touched_coords.append(f"{get_column_letter(ap_col)}{row_idx}")
                    touched_coords.append(f"{get_column_letter(am_col)}{row_idx}")
                    house_formula_str: str | None = None
                    if ah_col is not None and item.get("house_formula"):
                        house_formula_str = str(item["house_formula"])
                        hc = ws.cell(row_idx, int(ah_col), house_formula_str)
                        model_style.apply_cell_style(hc, "formula", is_link=True)
                        hc_ref = f"{get_column_letter(int(ah_col))}{row_idx}"
                        touched_coords.append(hc_ref)
                        touched_formula_coords.append(hc_ref)
                    allow_diff_formula = not item_missing_evidence
                    if is_eps_item:
                        if house_formula_str is not None:
                            house_sb = _infer_house_formula_share_basis(wb, target_sh, house_formula_str)
                            house_dil = _infer_house_formula_eps_dilution(wb, target_sh, house_formula_str)
                            dil_ok = (
                                eps_dilution in ("basic", "diluted")
                                and house_dil in ("basic", "diluted")
                                and house_dil == eps_dilution
                            )
                            if (
                                house_sb in ("ads", "ordinary")
                                and eps_sb == house_sb
                                and dil_ok
                                and not item_missing_evidence
                            ):
                                allow_diff_formula = True
                            else:
                                allow_diff_formula = False
                                if not (house_sb in ("ads", "ordinary") and eps_sb == house_sb):
                                    eps_mismatch_note = _format_eps_basis_mismatch_note(house_sb, eps_sb)
                                elif not dil_ok and eps_mismatch_note is None:
                                    eps_mismatch_note = "口径不同：EPS 稀释口径未对齐，待核实"
                        else:
                            allow_diff_formula = False
                            if (
                                model_eps_sb in ("ads", "ordinary")
                                and eps_sb in ("ads", "ordinary")
                                and model_eps_sb != eps_sb
                            ):
                                eps_mismatch_note = _format_eps_basis_mismatch_note(
                                    model_eps_sb, eps_sb, from_model=True
                                )
                    if allow_diff_formula and ad_col is not None and ah_col is not None:
                        c_let = get_column_letter(ac_col)
                        h_let = get_column_letter(int(ah_col))
                        d_let = get_column_letter(int(ad_col))
                        dc = ws.cell(
                            row_idx,
                            int(ad_col),
                            f'=IF(OR({c_let}{row_idx}="",{c_let}{row_idx}=0),"",({h_let}{row_idx}-{c_let}{row_idx})/ABS({c_let}{row_idx}))',
                        )
                        model_style.apply_cell_style(dc, "formula", is_ratio=True, is_percent=True)
                        dc_ref = f"{d_let}{row_idx}"
                        touched_coords.append(dc_ref)
                        touched_formula_coords.append(dc_ref)
                    if use_isolated:
                        isolated_lookup[(period.upper(), lookup_mkey)] = row_idx
                    else:
                        row_lookup[(period.upper(), lookup_mkey)] = (active_lay, row_idx)
                else:
                    if item_missing_evidence and ad_col is not None and ws.cell(row_idx, int(ad_col)).value is not None:
                        ws.cell(row_idx, int(ad_col)).value = None
                        touched_coords.append(f"{get_column_letter(int(ad_col))}{row_idx}")
                    if is_eps_item:
                        # Rewrite matched existing row's metric cell to carry the explicit basis label.
                        if eps_sb in ("ads", "ordinary"):
                            cur_m = ws.cell(row_idx, am_col).value
                            if (
                                not (isinstance(cur_m, str) and cur_m.strip().startswith("="))
                                and str(cur_m or "").strip() != display_metric
                            ):
                                ws.cell(row_idx, am_col, display_metric)
                                touched_coords.append(f"{get_column_letter(am_col)}{row_idx}")
                        # Compute/keep diff ONLY when House share basis and EPS dilution both match external consensus.
                        cur_house = ws.cell(row_idx, int(ah_col)).value if ah_col is not None else None
                        has_house_formula = isinstance(cur_house, str) and cur_house.strip().startswith("=")
                        if has_house_formula:
                            house_sb = _infer_house_formula_share_basis(wb, target_sh, cur_house)
                            house_dil = _infer_house_formula_eps_dilution(wb, target_sh, cur_house)
                            dil_ok = (
                                eps_dilution in ("basic", "diluted")
                                and house_dil in ("basic", "diluted")
                                and house_dil == eps_dilution
                            )
                            if (
                                not (house_sb in ("ads", "ordinary") and eps_sb == house_sb)
                                or not dil_ok
                                or item_missing_evidence
                            ):
                                if ad_col is not None and ws.cell(row_idx, int(ad_col)).value is not None:
                                    ws.cell(row_idx, int(ad_col)).value = None
                                    touched_coords.append(f"{get_column_letter(int(ad_col))}{row_idx}")
                                if not (house_sb in ("ads", "ordinary") and eps_sb == house_sb):
                                    eps_mismatch_note = _format_eps_basis_mismatch_note(house_sb, eps_sb)
                                elif not dil_ok and eps_mismatch_note is None:
                                    eps_mismatch_note = "口径不同：EPS 稀释口径未对齐，待核实"
                        else:
                            if ad_col is not None and ws.cell(row_idx, int(ad_col)).value is not None:
                                ws.cell(row_idx, int(ad_col)).value = None
                                touched_coords.append(f"{get_column_letter(int(ad_col))}{row_idx}")
                            if cur_house is not None and eps_mismatch_note is None:
                                eps_mismatch_note = _format_eps_basis_mismatch_note(None, eps_sb)
                            elif (
                                model_eps_sb in ("ads", "ordinary")
                                and eps_sb in ("ads", "ordinary")
                                and model_eps_sb != eps_sb
                            ):
                                eps_mismatch_note = _format_eps_basis_mismatch_note(
                                    model_eps_sb, eps_sb, from_model=True
                                )

                written_cons_val = float(eval_res["cons_raw"]) if item_missing_evidence else float(eval_res["cons_aligned"])
                cons_coord = f"{get_column_letter(ac_col)}{row_idx}"
                snap_cell = ws.cell(row_idx, ac_col, written_cons_val)
                model_style.apply_cell_style(snap_cell, "external_input")
                written_coords.append(cons_coord)
                touched_coords.append(cons_coord)

                if as_col is not None:
                    src_cell = ws.cell(row_idx, int(as_col), str(item.get("source_type") or source_type))
                    model_style.apply_cell_style(src_cell, "source_note")
                    touched_coords.append(f"{get_column_letter(int(as_col))}{row_idx}")
                if adt_col is not None:
                    dt_cell = ws.cell(row_idx, int(adt_col), str(item.get("as_of_date") or as_of_date))
                    model_style.apply_cell_style(dt_cell, "source_note")
                    touched_coords.append(f"{get_column_letter(int(adt_col))}{row_idx}")
                if arat_col is not None:
                    raw_rat = item.get("rationale")
                    if eps_mismatch_note:
                        if raw_rat is not None and str(raw_rat).strip():
                            r_txt = str(raw_rat).strip()
                            final_rat = r_txt if eps_mismatch_note in r_txt else f"{eps_mismatch_note}；{r_txt}"
                        else:
                            existing_rat = str(ws.cell(row_idx, int(arat_col)).value or "").strip()
                            if not existing_rat or existing_rat == eps_mismatch_note:
                                final_rat = eps_mismatch_note
                            elif eps_mismatch_note in existing_rat:
                                final_rat = existing_rat
                            else:
                                final_rat = f"{eps_mismatch_note}；{existing_rat}"
                        ws.cell(row_idx, int(arat_col), final_rat)
                        touched_coords.append(f"{get_column_letter(int(arat_col))}{row_idx}")
                    elif raw_rat is not None:
                        ws.cell(row_idx, int(arat_col), str(raw_rat))
                        touched_coords.append(f"{get_column_letter(int(arat_col))}{row_idx}")

                # Track any diff formula cell on this row so its cached value is refreshed, not left stale!
                if ad_col is not None:
                    d_coord = f"{get_column_letter(int(ad_col))}{row_idx}"
                    d_val = ws.cell(row_idx, int(ad_col)).value
                    if isinstance(d_val, str) and d_val.strip().startswith("="):
                        touched_formula_coords.append(d_coord)
                        diff_targets.append(
                            {
                                "diff_coord": d_coord,
                                "house_coord": f"{get_column_letter(int(ah_col))}{row_idx}" if ah_col is not None else None,
                                "cons_coord": cons_coord,
                                "cons_val": written_cons_val,
                                "is_new_row": is_new_row,
                            }
                        )

            # Collect every formula coordinate on target_sh so post-snapshot recalc fills all
            # formulas (including E2:E9 diff cells and C2:C9 cross-sheet House links).
            all_target_formula_coords: set[str] = set(touched_formula_coords)
            for _r, _c, _cell in model_style._iter_stored_cells(ws):
                _v = _cell.value
                if isinstance(_v, str) and _v.strip().startswith("="):
                    all_target_formula_coords.add(f"{get_column_letter(_c)}{_r}".upper())

            wb.save(editing_copy)
            sheet_names = list(wb.sheetnames)
        finally:
            wb.close()

        # Merge ONLY target_sh back into donor_copy so every untouched sheet (e.g. Model - JD, Model - BABA)
        # stays BYTE-FOR-BYTE identical to the pre-snapshot workbook (including ignoredErrors, ph, s, SST)!
        model_xlsx_hooks.merge_edited_sheets_into_donor(
            donor_copy, editing_copy, editing_copy, modified_sheets={target_sh}
        )
        model_edit._preserve_calcpr_from_donor(editing_copy, donor_copy)
        # Restore donor caches on ALL untouched sheets and untouched formulas, excluding target_sh formulas
        spec = {
            "cache_donor_path": str(donor_copy),
            "engine": "libreoffice",
            "allow_external_links": True,
            "skip_sheets": [s for s in sheet_names if s != target_sh],
            "skip_cells": {},
            "touched_cells": {target_sh: sorted(set(touched_coords))},
            "touched_formula_cells": {target_sh: sorted(all_target_formula_coords)},
            "recalc_target_cells": {target_sh: sorted(all_target_formula_coords)},
            "backfill_empty_formulas": True,
            "skip_error_writeback": True,
        }
        model_xlsx_hooks.restore_donor_cache(editing_copy, spec)
        recalc_res: dict[str, Any]
        if skip_recalc or not all_target_formula_coords:
            recalc_res = {
                "status": "skipped",
                "engine": "libreoffice",
                "written": False,
            }
            refreshed_diffs = _refresh_consensus_diff_caches(
                editing_copy, target_sh, donor_copy, diff_targets
            )
        else:
            recalc_mod = (
                recalc_mod_override
                if recalc_mod_override is not None
                else model_edit._load_module(
                    "_dalton_xlsx_recalc", model_edit._locate_xlsx_script("recalc.py")
                )
            )
            recalc_res = model_xlsx_hooks.recalculate_keep_cache(
                recalc_mod,
                editing_copy,
                int(recalc_timeout),
                set(),
                spec,
            )
            if recalc_res.get("status") in ("success", "errors_found") and recalc_res.get("written"):
                refreshed_diffs = sorted(
                    {str(t["diff_coord"]).upper() for t in diff_targets if t.get("diff_coord")}
                )
            else:
                # Fallback when LibreOffice is unavailable or fails: still deterministically
                # refresh simple diff & single-link House formula caches so E2:E9 stay populated.
                refreshed_diffs = _refresh_consensus_diff_caches(
                    editing_copy, target_sh, donor_copy, diff_targets
                )
        new_sha = model_fingerprint.file_sha256(editing_copy)
        touched_sorted = sorted(set(touched_coords))
        snap_sorted = sorted(set(written_coords))
        pub_rcpt = model_edit.publish_receipt_path(mpath)
        rcpt_doc: dict[str, Any] | None = None
        if pub_rcpt.is_file():
            loaded_rcpt = json.loads(pub_rcpt.read_text(encoding="utf-8"))
            if isinstance(loaded_rcpt, dict):
                rcpt_doc = loaded_rcpt
        explicit_run_id = run_id.strip() if (isinstance(run_id, str) and run_id.strip()) else None
        inferred_run_id = (
            str(rcpt_doc.get("run_id") or "").strip() or None if isinstance(rcpt_doc, dict) else None
        )
        eff_run_id = explicit_run_id or inferred_run_id
        ws_root = _find_workspace_root_for_model(mpath)
        if ws_root is not None:
            model_edit.verify_modeling_lock_ownership(
                ws_root,
                eff_run_id,
                allow_ancestor_run_id=(explicit_run_id is None and inferred_run_id is not None),
            )
        post_cm_sha: str | None = None
        new_cm_text: str | None = None
        receipt_path: Path | None = None
        if cp_obj is not None:
            if cp_obj.is_file():
                cm = json.loads(cp_obj.read_text(encoding="utf-8"))
                cm_touched = set(cm.setdefault("touched_cells", {}).get(target_sh) or ())
                cm_touched.update(touched_sorted)
                cm["touched_cells"][target_sh] = sorted(cm_touched)
                cm_snap = set(cm.setdefault("consensus_snapshot_cells", {}).get(target_sh) or ())
                cm_snap.update(snap_sorted)
                cm["consensus_snapshot_cells"][target_sh] = sorted(cm_snap)
                cm["candidate_sha256"] = new_sha
                new_cm_text = json.dumps(cm, indent=2, ensure_ascii=False) + "\n"
                post_cm_sha = model_edit._sha256_text(new_cm_text)
            # Write chained transition receipt BEFORE replacing mpath / coord_map.json
            # so there is zero crash window between file publish and receipt persistence.
            receipt_path = model_edit.record_candidate_transition(
                coord_map_path=cp_obj,
                model_path=mpath,
                op="write_snapshot",
                pre_model_sha256=pre_model_sha,
                post_model_sha256=new_sha,
                pre_coord_map_sha256=pre_cm_sha,
                post_coord_map_sha256=post_cm_sha,
            )
        # Stage transition record on publish receipt BEFORE replacing mpath so
        # any crash or write error between model swap and receipt commit leaves
        # a verifiable, retryable transition record (and never silently swallows
        # receipt commit failures).
        committed_rcpt_doc: dict[str, Any] | None = None
        if rcpt_doc is not None:
            if isinstance(rcpt_doc, dict):
                rcpt_sha = str(rcpt_doc.get("candidate_sha256") or "").strip().lower()
                rcpt_cm_sha = str(rcpt_doc.get("coord_map_sha256") or "").strip().lower()
                prior_pt = rcpt_doc.get("pending_transition")
                prior_pt_cm_ok = True
                if cp_obj is not None and pre_cm_sha and isinstance(prior_pt, dict):
                    pt_post_cm = str(prior_pt.get("post_coord_map_sha256") or "").strip().lower()
                    if pt_post_cm:
                        prior_pt_cm_ok = pt_post_cm == pre_cm_sha.lower()
                prior_pt_matches = (
                    isinstance(prior_pt, dict)
                    and str(prior_pt.get("pre_model_sha256") or "").strip().lower() == rcpt_sha
                    and str(prior_pt.get("post_model_sha256") or "").strip().lower() == pre_model_sha.lower()
                    and prior_pt_cm_ok
                )
                rcpt_direct_matches = rcpt_sha == pre_model_sha.lower() and (
                    cp_obj is None or not rcpt_cm_sha or not pre_cm_sha or rcpt_cm_sha == pre_cm_sha.lower()
                )
                if not (rcpt_direct_matches or prior_pt_matches):
                    raise ValueError(
                        f"Refusing write-snapshot: existing publish receipt {pub_rcpt} does not match "
                        f"current workbook/coord_map (receipt_sha={rcpt_sha[:12]!r}, disk_sha={pre_model_sha[:12]!r})"
                    )
                if rcpt_direct_matches or prior_pt_matches:
                    staged_rcpt_doc = dict(rcpt_doc)
                    prev_trs = staged_rcpt_doc.get("transitions")
                    rcpt_trs = list(prev_trs) if isinstance(prev_trs, list) else []
                    if prior_pt_matches:
                        prior_tr_item = {
                            "op": str(prior_pt.get("op") or "write_snapshot"),
                            "pre_model_sha256": rcpt_sha,
                            "post_model_sha256": pre_model_sha.lower(),
                        }
                        if not rcpt_trs or rcpt_trs[-1] != prior_tr_item:
                            rcpt_trs.append(prior_tr_item)
                        staged_rcpt_doc["candidate_sha256"] = pre_model_sha.lower()
                        prior_post_cm = str(prior_pt.get("post_coord_map_sha256") or "").strip().lower()
                        if prior_post_cm:
                            staged_rcpt_doc["coord_map_sha256"] = prior_post_cm
                        staged_rcpt_doc["transitions"] = rcpt_trs
                    staged_rcpt_doc["pending_transition"] = {
                        "op": "write_snapshot",
                        "pre_model_sha256": pre_model_sha.lower(),
                        "post_model_sha256": new_sha.lower(),
                        "pre_coord_map_sha256": pre_cm_sha.lower() if pre_cm_sha else None,
                        "post_coord_map_sha256": post_cm_sha.lower() if post_cm_sha else None,
                        "transition_receipt_path": str(receipt_path) if receipt_path is not None else None,
                    }
                    tmp_pre_rcpt = pub_rcpt.with_name(f".{pub_rcpt.name}.{os.getpid()}.pre.tmp")
                    tmp_pre_rcpt.write_text(
                        json.dumps(staged_rcpt_doc, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8",
                    )
                    os.replace(tmp_pre_rcpt, pub_rcpt)

                    committed_rcpt_doc = dict(staged_rcpt_doc)
                    committed_rcpt_doc["candidate_sha256"] = new_sha.lower()
                    if post_cm_sha:
                        committed_rcpt_doc["coord_map_sha256"] = post_cm_sha.lower()
                    if cp_obj is not None:
                        cm_abs = cp_obj.expanduser().resolve()
                        if ws_root is not None:
                            try:
                                committed_rcpt_doc["coord_map_path"] = cm_abs.relative_to(ws_root).as_posix()
                            except ValueError:
                                committed_rcpt_doc["coord_map_path"] = cm_abs.name
                        committed_rcpt_doc["coord_map_abs_path"] = str(cm_abs)
                    committed_rcpt_doc.pop("pending_transition", None)
                    tr_item = {
                        "op": "write_snapshot",
                        "pre_model_sha256": pre_model_sha.lower(),
                        "post_model_sha256": new_sha.lower(),
                    }
                    final_trs = list(rcpt_trs)
                    if not final_trs or final_trs[-1] != tr_item:
                        final_trs.append(tr_item)
                    committed_rcpt_doc["transitions"] = final_trs
                    if ws_root is not None and isinstance(committed_rcpt_doc.get("temp_files"), list):
                        live_temps = model_edit._filter_existing_temp_files(ws_root, committed_rcpt_doc.get("temp_files"))
                        if live_temps:
                            committed_rcpt_doc["temp_files"] = live_temps
                        else:
                            committed_rcpt_doc.pop("temp_files", None)

        os.replace(editing_copy, mpath)
        # Atomically persist coord_map.json BEFORE committing publish receipt so
        # a committed receipt always guarantees both candidate and coord_map are in sync.
        if cp_obj is not None and new_cm_text is not None:
            tmp_cm = cp_obj.with_name(f".{cp_obj.name}.{os.getpid()}.tmp")
            tmp_cm.write_text(new_cm_text, encoding="utf-8")
            os.replace(tmp_cm, cp_obj)
        if committed_rcpt_doc is not None:
            tmp_rcpt = pub_rcpt.with_name(f".{pub_rcpt.name}.{os.getpid()}.tmp")
            tmp_rcpt.write_text(
                json.dumps(committed_rcpt_doc, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_rcpt, pub_rcpt)

    snap_result: dict[str, Any] = {
        "status": "ok",
        "model_path": str(mpath),
        "model_sha256": new_sha,
        "sheet": target_sh,
        "layout_mode": layout_mode,
        "consensus_snapshot_cells": {target_sh: snap_sorted},
        "touched_cells": {target_sh: touched_sorted},
        "refreshed_diff_cells": refreshed_diffs,
        "recalc_status": recalc_res.get("status"),
        "recalc_result": recalc_res,
        "written_count": len(written_coords),
        "receipt_path": str(receipt_path) if receipt_path is not None else None,
    }
    if skipped_items:
        snap_result["skipped_items"] = skipped_items
    return snap_result


def _extract_house_values_from_model(
    model_path: Path,
    ticker: str,
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, Any]]:
    """Read House cached values and reporting basis from ``model_path`` (read-only)."""
    fp = model_fingerprint.build_fingerprint(model_path, ticker=ticker)

    # Locate target company's Model sheet via shared selector
    target_sheet = _select_target_model_sheet(fp, ticker)

    house_map: dict[tuple[str, str], dict[str, Any]] = {}
    model_basis: dict[str, Any] = {
        "target_sheet": target_sheet,
        "model_periods": set(),
        "fiscal_year_end_month": 12,
        "unit_text": None,
        "unit_scale": None,
        "unit_scale_explicit": False,
        "unit_text_present": False,
        "currency": None,
        "percent_storage": None,
        "basis_status": "unknown",
        "basis_detail": "",
        "accounting_basis": "GAAP",
        "share_basis": None,
    }

    # Inspect target sheet header rows (rows 1..4) for explicit share basis (e.g. "except per ADS data" / "per share")
    sheet_header_text = ""
    if target_sheet:
        wb_hdr = openpyxl.load_workbook(model_path, data_only=True)
        try:
            if target_sheet in wb_hdr.sheetnames:
                ws_h = wb_hdr[target_sheet]
                hdr_parts: list[str] = []
                for rh in range(1, min(5, ws_h.max_row + 1)):
                    for ch in range(1, min(10, ws_h.max_column + 1)):
                        hv = ws_h.cell(rh, ch).value
                        if isinstance(hv, str) and hv.strip():
                            hdr_parts.append(hv.strip())
                sheet_header_text = " ".join(hdr_parts)
        finally:
            wb_hdr.close()

    if target_sheet and target_sheet in fp["sheets"]:
        sh_data = fp["sheets"][target_sheet]
        p_axis = sh_data.get("period_axis") or {}
        ws_basis_dir = _find_basis_workspace_dir(model_path, ticker)
        resolved_basis = model_basis_mod.resolve_model_basis(
            ws_basis_dir, ticker, target_sheet, fp
        )
        b_status = str(resolved_basis.get("status") or "unknown")
        model_basis["basis_status"] = b_status
        model_basis["basis_detail"] = str(resolved_basis.get("detail") or "")
        model_basis["percent_storage"] = resolved_basis.get("percent_storage")
        model_basis["fiscal_year_end_month"] = resolved_basis.get("fiscal_year_end_month", 12)
        unit_text = str(p_axis.get("unit_text") or "")
        model_basis["unit_text"] = unit_text
        model_basis["unit_text_present"] = bool(unit_text)
        if b_status in ("declared", "header"):
            r_scale = resolved_basis.get("unit_scale")
            model_basis["unit_scale"] = float(r_scale) if r_scale is not None else None
            model_basis["unit_scale_explicit"] = model_basis["unit_scale"] is not None
            model_basis["currency"] = resolved_basis.get("currency")
        else:
            model_basis["unit_scale"] = None
            model_basis["unit_scale_explicit"] = False
            model_basis["currency"] = None

        header_combined = f"{unit_text} {sheet_header_text}"
        sheet_share_basis = _detect_explicit_share_basis_text(header_combined)
        if sheet_share_basis in ("ads", "ordinary"):
            model_basis["share_basis"] = sheet_share_basis

        anchors = sh_data.get("semantic_anchors") or {}
        anchor_rows: dict[str, int | None] = {
            "total_revenue": anchors.get("total_revenue_row"),
            "gross_profit": anchors.get("gross_profit_row"),
            "operating_income": anchors.get("operating_income_row"),
            "net_income": anchors.get("net_income_row"),
        }
        lim = sh_data.get("line_item_map") or {}
        eps_row_idx = anchors.get("eps_row")
        if eps_row_idx is not None:
            eps_lbl = str((lim.get(str(eps_row_idx)) or {}).get("label") or "").strip()
            eps_row_sb = _detect_explicit_share_basis_text(eps_lbl) or sheet_share_basis
            if eps_row_sb in ("ads", "ordinary") and model_basis["share_basis"] is None:
                model_basis["share_basis"] = eps_row_sb
            eps_dil = _detect_eps_dilution(eps_lbl)
            if eps_dil in ("diluted", "both") and eps_row_sb in ("ads", "ordinary"):
                anchor_rows["diluted_eps"] = int(eps_row_idx)
        for row_s, rmeta in lim.items():
            lbl = str(rmeta.get("label") or "").strip()
            if not lbl:
                continue
            r_idx = int(row_s)
            is_eps_row = _is_eps_metric("", lbl)
            if is_eps_row:
                dil = _detect_eps_dilution(lbl)
                row_sb = _detect_explicit_share_basis_text(lbl) or sheet_share_basis or "unspecified"
                if row_sb in ("ads", "ordinary") and model_basis["share_basis"] is None:
                    model_basis["share_basis"] = row_sb
                if dil == "diluted":
                    anchor_rows.setdefault(f"diluted_eps_{row_sb}", r_idx)
                    if row_sb in ("ads", "ordinary"):
                        anchor_rows.setdefault("diluted_eps", r_idx)
                elif dil == "basic":
                    anchor_rows.setdefault(f"basic_eps_{row_sb}", r_idx)
                    if row_sb in ("ads", "ordinary"):
                        anchor_rows.setdefault("basic_eps", r_idx)
                elif dil == "both":
                    anchor_rows.setdefault(f"diluted_eps_{row_sb}", r_idx)
                    anchor_rows.setdefault(f"basic_eps_{row_sb}", r_idx)
                    if row_sb in ("ads", "ordinary"):
                        anchor_rows.setdefault("diluted_eps", r_idx)
                        anchor_rows.setdefault("basic_eps", r_idx)
                else:
                    anchor_rows.setdefault(f"eps_{row_sb}_unspecified", r_idx)
            else:
                r_mkey = _normalize_metric_key(lbl)
                if r_mkey and r_mkey not in anchor_rows:
                    anchor_rows[r_mkey] = r_idx
        cells = sh_data.get("cells") or {}
        cols = p_axis.get("columns") or {}

        for col_l, cinfo in cols.items():
            if cinfo.get("kind") not in ("annual", "quarter"):
                continue
            raw_p = str(cinfo.get("raw") or "").strip().upper()
            norm_p = str(cinfo.get("normalized") or raw_p).upper()
            model_basis["model_periods"].add(raw_p)
            model_basis["model_periods"].add(norm_p)
            rev_row = anchor_rows.get("total_revenue")
            rev_val = None
            if rev_row:
                rc = cells.get(f"{col_l}{rev_row}", {}).get("cached_value")
                if isinstance(rc, (int, float)):
                    rev_val = float(rc)

            for mkey, r_idx in anchor_rows.items():
                if not r_idx:
                    continue
                coord = f"{col_l}{r_idx}"
                cmeta = cells.get(coord)
                if not cmeta:
                    continue
                val = cmeta.get("cached_value")
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    margin = (
                        float(val) / rev_val
                        if (mkey in ("operating_income", "net_income") and rev_val and abs(rev_val) > 1e-9)
                        else None
                    )
                    entry = {
                        "value": float(val),
                        "sheet": target_sheet,
                        "cell": coord,
                        "margin": margin,
                        "revenue": rev_val,
                    }
                    house_map[(raw_p, mkey)] = entry
                    house_map[(norm_p, mkey)] = entry

    # Also read rationales already recorded in vs Consensus sheet (auto-detected layouts)
    rationales: dict[tuple[str, str], str] = {}
    wb = openpyxl.load_workbook(model_path, data_only=True)
    try:
        con_sh = _find_consensus_sheet(wb)
        if con_sh:
            ws = wb[con_sh]
            layouts = _detect_consensus_table_layouts(ws)
            if layouts:
                for lay in layouts:
                    rat_c = lay.get("rationale_col")
                    if rat_c is None:
                        continue
                    for r in range(int(lay["data_start_row"]), int(lay["data_end_row"]) + 1):
                        p = str(ws.cell(r, int(lay["period_col"])).value or "").strip().upper()
                        m = _consensus_metric_key(str(ws.cell(r, int(lay["metric_col"])).value or ""))
                        rat = str(ws.cell(r, int(rat_c)).value or "").strip()
                        if p and m and rat:
                            rationales[(p, m)] = rat
            else:
                for r in range(2, ws.max_row + 1):
                    p = str(ws.cell(r, 1).value or "").strip().upper()
                    m = _consensus_metric_key(str(ws.cell(r, 2).value or ""))
                    rat = str(ws.cell(r, 8).value or "").strip()
                    if p and m and rat:
                        rationales[(p, m)] = rat
    finally:
        wb.close()

    model_basis["sheet_rationales"] = {f"{k[0]}|{k[1]}": v for k, v in rationales.items()}
    return house_map, model_basis


def _parse_consensus_unit_scale(
    raw_scale: Any,
    raw_unit_text: Any,
) -> tuple[float | None, bool]:
    """Parse explicit consensus monetary unit multiplier using the shared model/consensus parser."""
    return model_fingerprint.parse_unit_scale(raw_scale, raw_unit_text)


def _is_monetary_amount_metric(mkey: str, cat: str) -> bool:
    if cat == "opex_ratio" or any(k in mkey for k in ("margin", "ratio", "pct", "eps", "epads", "per_share")):
        return False
    return cat in ("revenue", "segment_revenue", "profit_eps")


_EPS_ADS_RE = re.compile(
    r"(?:epads|per[\s_-]*ads|\bads\b|\badr\b|每\s*ads)",
    re.IGNORECASE,
)
_EPS_ORDINARY_RE = re.compile(
    r"(?:per[\s_-]*(?:ordinary[\s_-]*|common[\s_-]*)?share|\bordinary\b|每普通股|每\s*普通股|每股(?!(?:\s*ads|收益|盈利)))",
    re.IGNORECASE,
)


def _detect_explicit_share_basis_text(text: str) -> str | None:
    """Return ``'ads'`` or ``'ordinary'`` ONLY when explicitly declared (using word boundaries)."""
    s = str(text or "").strip()
    if not s:
        return None
    has_ads = bool(_EPS_ADS_RE.search(s))
    has_ord = bool(_EPS_ORDINARY_RE.search(s))
    if has_ads and has_ord:
        return None
    if has_ads:
        return "ads"
    if has_ord:
        return "ordinary"
    return None


def _is_eps_metric(mkey: str, label: str = "") -> bool:
    low = f"{mkey} {label}".lower()
    return any(tok in low for tok in ("eps", "epads", "per share", "per ads", "每股收益", "每股盈利", "每ads", "每 ads"))


_EPS_UNIT_SUFFIX_RE = re.compile(
    r"[（(]\s*(?:每\s*ADS|每\s*普通股|每股|per[\s_-]*ads|per[\s_-]*(?:ordinary[\s_-]*|common[\s_-]*)?share)\s*[）)]\s*$",
    re.IGNORECASE,
)


def _consensus_metric_key(
    raw_metric: str,
    *,
    segment: str | None = None,
    share_basis: str | None = None,
) -> str:
    """Shared metric key for consensus snapshot rows and sheet rationale lookup.

    Preserves ``::ads`` / ``::ordinary`` separation for EPS metrics while stripping
    display unit suffixes like ``（每 ADS）`` / ``（每股）`` before normalizing.
    """
    raw = str(raw_metric or "").strip()
    stripped = _EPS_UNIT_SUFFIX_RE.sub("", raw).strip()
    base_k = _normalize_metric_key(stripped or raw, segment=segment)
    if _is_eps_metric(base_k, raw):
        sb = share_basis or _detect_explicit_share_basis_text(raw)
        if sb in ("ads", "ordinary"):
            return f"{base_k}::{sb}"
    return base_k


def _detect_eps_dilution(
    label: str = "",
    item_obj: dict[str, Any] | None = None,
    c_basis: dict[str, Any] | None = None,
) -> str:
    """Return ``'basic'``, ``'diluted'``, ``'both'``, or ``'unspecified'`` for an EPS label/item."""
    parts = [str(label or "")]
    if isinstance(item_obj, dict):
        parts.extend(
            str(x or "")
            for x in (
                item_obj.get("eps_type"),
                item_obj.get("dilution"),
                item_obj.get("metric"),
                item_obj.get("label"),
                (item_obj.get("basis") or {}).get("eps_type") if isinstance(item_obj.get("basis"), dict) else None,
                (item_obj.get("basis") or {}).get("dilution") if isinstance(item_obj.get("basis"), dict) else None,
            )
        )
    if isinstance(c_basis, dict):
        parts.extend(str(x or "") for x in (c_basis.get("eps_type"), c_basis.get("dilution")))
    low = " ".join(parts).lower()
    has_basic = ("basic" in low) or ("基本" in low)
    has_diluted = ("diluted" in low) or ("稀释" in low) or ("摊薄" in low)
    if has_basic and has_diluted:
        return "both"
    if has_basic:
        return "basic"
    if has_diluted:
        return "diluted"
    return "unspecified"


def _detect_eps_share_basis(
    metric_lbl: str,
    item_obj: dict[str, Any],
    c_basis: dict[str, Any],
    model_basis: dict[str, Any],
) -> tuple[str | None, str | None]:
    """Return ``(share_basis_code, unit_zh)`` ONLY when explicitly declared; never guesses ``'ordinary'``."""
    raw_fields = " ".join(
        str(x or "")
        for x in (
            item_obj.get("share_basis"),
            item_obj.get("unit"),
            item_obj.get("unit_text"),
            (item_obj.get("basis") or {}).get("share_basis") if isinstance(item_obj.get("basis"), dict) else None,
            metric_lbl,
        )
    )
    explicit_item = _detect_explicit_share_basis_text(raw_fields)
    if explicit_item == "ads":
        return "ads", "每 ADS"
    if explicit_item == "ordinary":
        return "ordinary", "每股"
    # Fall back ONLY to explicit consensus-level share_basis (never silently guess "ordinary")
    top_sb = _detect_explicit_share_basis_text(str(c_basis.get("share_basis") or ""))
    if top_sb == "ads":
        return "ads", "每 ADS"
    if top_sb == "ordinary":
        return "ordinary", "每股"
    # When consensus didn't state share_basis at all, still preserve None so missing_evidence triggers
    _ = model_basis
    return None, None


def _format_eps_metric_with_unit(metric_lbl: str, unit_zh: str) -> str:
    clean = str(metric_lbl or "EPS").strip()
    low = clean.lower()
    if unit_zh == "每 ADS" and ("每 ads" in low or "每ads" in low):
        return clean
    if f"（{unit_zh}）" in clean or f"({unit_zh})" in clean:
        return clean
    if unit_zh == "每股" and ("每普通股" in clean or "每 普通股" in clean):
        return clean
    return f"{clean}（{unit_zh}）"


def _format_item_unit(
    mkey: str,
    cat: str,
    metric_lbl: str,
    item_obj: dict[str, Any],
    c_basis: dict[str, Any],
    model_basis: dict[str, Any],
) -> tuple[str, str | None]:
    """Return ``(display_unit, eps_share_basis)`` for a consensus diff row."""
    item_basis_dict = item_obj.get("basis") if isinstance(item_obj.get("basis"), dict) else {}
    curr = str(
        item_obj.get("currency")
        or item_basis_dict.get("currency")
        or c_basis.get("currency")
        or model_basis.get("currency")
        or ""
    ).strip()
    if _is_eps_metric(mkey, metric_lbl):
        sb_code, unit_zh = _detect_eps_share_basis(metric_lbl, item_obj, c_basis, model_basis)
        if unit_zh:
            return (f"{curr}/{unit_zh}" if curr else unit_zh), sb_code
        return (curr or "EPS(口径未明)"), None
    if cat == "opex_ratio" or any(tok in mkey for tok in ("margin", "ratio", "rate", "pct")):
        return "%", None
    u_txt = str(model_basis.get("unit_text") or "").strip()
    if not u_txt and model_basis.get("basis_status") in ("declared", "header"):
        u_txt = str(
            model_basis_mod.format_basis_unit_label(
                model_basis.get("currency"), model_basis.get("unit_scale")
            )
            or ""
        ).strip()
    if not u_txt:
        u_txt = str(item_obj.get("unit_text") or item_obj.get("unit") or "").strip()
    if u_txt:
        return u_txt, None
    return curr or "-", None


def compute_consensus_diff(
    *,
    model_path: str | Path,
    ticker: str,
    research_dir: str | Path,
    consensus_path: str | Path | None = None,
    consensus_data: dict[str, Any] | None = None,
    thresholds: dict[str, float] | None = None,
    rationales: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Compute House-vs-Consensus diff bound to live ``model_sha256`` and write ``model_dump/consensus-diff.*``."""
    mpath = Path(model_path).expanduser().resolve()
    if not mpath.is_file():
        raise FileNotFoundError(f"model workbook not found: {mpath}")
    rdir = Path(research_dir).expanduser().resolve()
    dump_dir = rdir / "model_dump"
    dump_dir.mkdir(parents=True, exist_ok=True)

    model_sha = model_fingerprint.file_sha256(mpath)
    eff_thresholds = dict(DEFAULT_THRESHOLDS)
    if thresholds:
        for k, v in thresholds.items():
            eff_thresholds[k] = float(v)

    data = consensus_data
    cpath_str: str | None = None
    source_provided = consensus_data is not None
    if data is None and consensus_path is not None:
        cp = Path(consensus_path).expanduser().resolve()
        cpath_str = str(cp)
        if cp.is_file():
            source_provided = True
            data = json.loads(cp.read_text(encoding="utf-8"))

    json_out = dump_dir / "consensus-diff.json"
    md_out = dump_dir / "consensus-diff.md"

    if not source_provided or data is None:
        warn_msg = (
            f"未找到一致预期文件 {cpath_str}（未运行一致预期比对）"
            if cpath_str
            else "未提供一致预期输入文件（未运行一致预期比对）"
        )
        report: dict[str, Any] = {
            "schema_version": 1,
            "status": "missing_evidence",
            "empty_reason": "not_run",
            "ticker": ticker.strip().upper(),
            "model_path": str(mpath),
            "model_sha256": model_sha,
            "consensus_source": cpath_str,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "basis_alignment": {"aligned": False, "warnings": [warn_msg]},
            "thresholds": eff_thresholds,
            "items": [],
            "exceeds_count": 0,
            "missing_rationale_count": 0,
        }
        json_out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        md_out.write_text(
            f"# Consensus Diff ({ticker.upper()})\n\n"
            f"- **Model**: `{mpath.name}` (`sha256: {model_sha}`)\n"
            f"- **model_sha256**: `{model_sha}`\n"
            f"- **Status**: `missing_evidence`（未运行一致预期比对：`not_run`，{warn_msg}）\n",
            encoding="utf-8",
        )
        return report

    house_map, model_basis = _extract_house_values_from_model(mpath, ticker)
    sheet_rats = model_basis.pop("sheet_rationales", {})

    diff_conflict = model_basis.get("basis_status") == "conflict"
    diff_fy_raw = model_basis.get("fiscal_year_end_month")
    # Only a fiscal-year conflict leaves the year-end unresolved; a unit or currency conflict keeps period mapping.
    diff_fy_end: int | None = (
        int(diff_fy_raw) if diff_fy_raw is not None else (None if diff_conflict else 12)
    )
    diff_conflict_detail = (
        str(model_basis.get("basis_detail") or "model_basis conflict").strip()
        if diff_conflict and diff_fy_end is None
        else None
    )
    norm_data, empty_reason, empty_detail = _normalize_consensus_payload(
        data,
        fy_end_month=diff_fy_end,
        fy_conflict_detail=diff_conflict_detail,
    )
    if empty_reason is not None or not (norm_data.get("items") or norm_data.get("estimates")):
        eff_empty_reason = empty_reason or "source_empty"
        eff_detail = empty_detail or "有效预测项为 0"
        warn_msg = (
            f"一致预期来源返回异常/为空（{eff_detail}），已运行比对但无可用数据"
            if eff_empty_reason == "source_error"
            else f"一致预期来源返回为空（{eff_detail}），已运行比对但无可用数据"
        )
        report = {
            "schema_version": 1,
            "status": "missing_evidence",
            "empty_reason": eff_empty_reason,
            "empty_detail": eff_detail,
            "ticker": ticker.strip().upper(),
            "model_path": str(mpath),
            "model_sha256": model_sha,
            "consensus_source": cpath_str or (data.get("source") if isinstance(data, dict) else None),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "basis_alignment": {"aligned": False, "warnings": [warn_msg]},
            "thresholds": eff_thresholds,
            "items": [],
            "exceeds_count": 0,
            "missing_rationale_count": 0,
        }
        json_out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        status_zh = "来源返回错误" if eff_empty_reason == "source_error" else "来源返回为空"
        md_out.write_text(
            f"# Consensus Diff ({ticker.upper()})\n\n"
            f"- **Model**: `{mpath.name}` (`sha256: {model_sha}`)\n"
            f"- **model_sha256**: `{model_sha}`\n"
            f"- **Status**: `missing_evidence`（{status_zh}：`{eff_empty_reason}`，{eff_detail}；已运行比对，与未跑比对区分）\n",
            encoding="utf-8",
        )
        return report

    data = norm_data

    # 5-dimension basis alignment check (§5.2 item 3)
    c_basis = data.get("basis") or {}
    basis_warnings: list[str] = []
    checks: dict[str, dict[str, Any]] = {}
    for dim, m_val, c_val in (
        ("fiscal_year_end_month", model_basis.get("fiscal_year_end_month"), c_basis.get("fiscal_year_end_month")),
        ("currency", model_basis.get("currency"), c_basis.get("currency")),
        ("accounting_basis", model_basis.get("accounting_basis"), c_basis.get("accounting_basis")),
        ("share_basis", model_basis.get("share_basis"), c_basis.get("share_basis")),
    ):
        aligned = _basis_dim_matches(dim, m_val, c_val)
        if not aligned:
            basis_warnings.append(f"{dim} mismatch: model={m_val!r} vs consensus={c_val!r}")
        checks[dim] = {"model": m_val, "consensus": c_val, "aligned": aligned}

    reflects_latest = c_basis.get("reflects_latest_earnings")
    checks["reflects_latest_earnings"] = {
        "consensus": reflects_latest,
        "aligned": reflects_latest is not False,
    }
    if reflects_latest is False:
        basis_warnings.append("consensus snapshot does not yet reflect the latest earnings release")

    m_basis_status = str(
        model_basis.get("basis_status")
        or ("header" if model_basis.get("unit_scale") is not None else "unknown")
    )
    m_basis_detail = str(model_basis.get("basis_detail") or "").strip()
    checks["model_basis"] = {
        "status": m_basis_status,
        "detail": m_basis_detail,
        "currency": model_basis.get("currency"),
        "unit_scale": model_basis.get("unit_scale"),
        "aligned": m_basis_status in ("declared", "header"),
    }

    m_scale_raw = model_basis.get("unit_scale")
    m_scale: float | None = float(m_scale_raw) if m_scale_raw is not None else None
    m_scale_explicit = m_scale is not None
    c_scale_top, c_scale_top_exp = _parse_consensus_unit_scale(
        c_basis.get("unit_scale"),
        c_basis.get("unit") or c_basis.get("unit_text") or c_basis.get("scale"),
    )
    top_scale_aligned = True
    if m_basis_status == "conflict":
        top_scale_aligned = False
        basis_warnings.append(
            f"model_basis conflict: {m_basis_detail}；{_basis_next_step_hint(model_basis)}"
        )
    elif m_basis_status == "unknown":
        top_scale_aligned = False
        reason = m_basis_detail or f"model unit missing/unrecognized ({model_basis.get('unit_text')!r})"
        if c_scale_top_exp and c_scale_top is None:
            basis_warnings.append(
                f"unit_scale unrecognized: consensus={c_basis.get('unit_scale') or c_basis.get('unit') or c_basis.get('unit_text')!r}"
            )
        if c_scale_top_exp and c_scale_top is not None:
            basis_warnings.append(
                f"unit_scale mismatch: {reason} (consensus scale={c_scale_top:g})；{_basis_next_step_hint(model_basis)}"
            )
        else:
            basis_warnings.append(
                f"model_basis unknown: {reason}；{_basis_next_step_hint(model_basis)}"
            )
    elif c_scale_top_exp:
        if c_scale_top is None:
            top_scale_aligned = False
            basis_warnings.append(
                f"unit_scale unrecognized: consensus={c_basis.get('unit_scale') or c_basis.get('unit') or c_basis.get('unit_text')!r}"
            )
        elif not m_scale_explicit:
            top_scale_aligned = False
            reason = m_basis_detail or f"model unit missing/unrecognized ({model_basis.get('unit_text')!r})"
            basis_warnings.append(
                f"unit_scale mismatch: {reason} (consensus scale={c_scale_top:g})；{_basis_next_step_hint(model_basis)}"
            )
    checks["unit_scale"] = {
        "model": m_scale,
        "consensus": c_scale_top,
        "aligned": top_scale_aligned,
    }

    raw_items = list(data.get("items") or data.get("estimates") or [])
    diff_rows: list[dict[str, Any]] = []
    exceeds_count = 0
    missing_rationale_count = 0
    unaligned_count = 0

    for item in raw_items:
        cons_val = item.get("consensus")
        if cons_val is None:
            continue
        eval_res = _evaluate_consensus_item_alignment(
            item,
            c_basis=c_basis,
            model_basis=model_basis,
            house_map=house_map,
        )
        period = eval_res["period"]
        p_up = eval_res["p_up"]
        p_norm = eval_res["p_norm"]
        p_kind = eval_res["p_kind"]
        segment_lbl = eval_res["segment_lbl"]
        display_metric = eval_res["display_metric"]
        mkey = eval_res["mkey"]
        cat = eval_res["cat"]
        row_unit = eval_res["row_unit"]
        eps_sb = eval_res["eps_sb"]
        eps_dilution = eval_res["eps_dilution"]
        h_entry = eval_res["h_entry"]
        house_val = eval_res["house_val"]
        house_cell = eval_res["house_cell"]
        house_margin = eval_res["house_margin"]
        cons_raw_f = eval_res["cons_raw"]
        cons_f = eval_res["cons_aligned"]
        scale_factor = eval_res["scale_factor"]
        item_warns = eval_res["basis_warnings"]
        item_aligned = eval_res["basis_aligned"]

        cons_margin = item.get("consensus_margin")
        if cons_margin is None and h_entry and h_entry.get("revenue") and mkey in ("operating_income", "net_income"):
            cons_margin = cons_f / h_entry["revenue"]

        # Codex R3 #5 / R4 #3: when reporting/currency/unit_scale basis is unaligned, record missing_evidence
        # and do NOT feed unaligned raw numbers into threshold / missing-rationale judgment!
        if not item_aligned:
            unaligned_count += 1
            diff_rows.append(
                {
                    "period": period,
                    "period_kind": p_kind,
                    "metric": display_metric,
                    "metric_key": mkey,
                    "unit": row_unit,
                    "share_basis": eps_sb,
                    "eps_dilution": eps_dilution,
                    "category": cat,
                    "status": "missing_evidence",
                    "basis_aligned": False,
                    "basis_warnings": item_warns,
                    "house": house_val,
                    "house_cell": house_cell,
                    "consensus": cons_raw_f,
                    "consensus_raw": cons_raw_f,
                    "scale_factor": scale_factor,
                    "diff_abs": None,
                    "diff_pct": None,
                    "diff_bp": None,
                    "comparison_mode": "unaligned",
                    "threshold": "basis_unaligned (missing_evidence)",
                    "exceeds_threshold": False,
                    "rationale": str(item.get("rationale") or "").strip(),
                    "missing_rationale": False,
                    "source_type": str(item.get("source_type") or data.get("source_type") or "Market Consensus"),
                }
            )
            continue

        diff_abs = (house_val - cons_f) if house_val is not None else None
        diff_pct = (
            (house_val - cons_f) / abs(cons_f)
            if (house_val is not None and abs(cons_f) > 1e-9)
            else None
        )

        # Threshold evaluation (§5.2 & §8.7) — only after basis alignment!
        exceeds = False
        threshold_desc = ""
        metric_mode = "pct"
        diff_bp: float | None = None

        if house_val is not None:
            if cat == "revenue":
                thr = eff_thresholds["revenue_pct"]
                threshold_desc = f"±{thr * 100:.1f}%"
                exceeds = diff_pct is not None and abs(diff_pct) > thr
            elif cat == "segment_revenue":
                thr = eff_thresholds["segment_revenue_pct"]
                threshold_desc = f"±{thr * 100:.1f}%"
                exceeds = diff_pct is not None and abs(diff_pct) > thr
            elif cat == "opex_ratio":
                metric_mode = "bp"
                diff_bp = (house_val - cons_f) * 10000.0
                thr_bp = eff_thresholds["opex_ratio_bp"]
                threshold_desc = f"±{thr_bp:.0f}bp"
                exceeds = abs(diff_bp) > thr_bp
            else:
                # Profit / EPS: apply §8.7 breakeven margin guard when |margin| < 3%
                use_bp = (
                    mkey in ("operating_income", "net_income")
                    and house_margin is not None
                    and cons_margin is not None
                    and (
                        abs(float(house_margin)) < eff_thresholds["breakeven_margin_abs"]
                        or abs(float(cons_margin)) < eff_thresholds["breakeven_margin_abs"]
                    )
                )
                if use_bp:
                    metric_mode = "bp"
                    diff_bp = (float(house_margin) - float(cons_margin)) * 10000.0
                    thr_bp = eff_thresholds["breakeven_margin_bp"]
                    threshold_desc = f"±{thr_bp:.0f}bp (near breakeven)"
                    exceeds = abs(diff_bp) > thr_bp
                else:
                    thr = eff_thresholds["profit_eps_pct"]
                    threshold_desc = f"±{thr * 100:.1f}%"
                    exceeds = diff_pct is not None and abs(diff_pct) > thr

        rat_mkey = _consensus_metric_key(display_metric, segment=segment_lbl, share_basis=eps_sb)
        rat_key = f"{p_up}|{rat_mkey}"
        legacy_rat_key = f"{p_up}|{mkey}"
        norm_rat_key = f"{p_norm}|{rat_mkey}"
        rationale = (
            (rationales or {}).get(rat_key)
            or ((rationales or {}).get(legacy_rat_key) if legacy_rat_key != rat_key else None)
            or item.get("rationale")
            or sheet_rats.get(rat_key)
            or (sheet_rats.get(norm_rat_key) if norm_rat_key != rat_key else None)
            or ""
        ).strip()
        # The auto-written basis note ("口径不同：…") is not an analyst rationale.
        if rationale.startswith("口径不同："):
            rationale = ""
        missing_rat = bool(exceeds and not rationale)
        if exceeds:
            exceeds_count += 1
        if missing_rat:
            missing_rationale_count += 1

        diff_rows.append(
            {
                "period": period,
                "period_kind": p_kind,
                "metric": display_metric,
                "metric_key": mkey,
                "unit": row_unit,
                "share_basis": eps_sb,
                "eps_dilution": eps_dilution,
                "category": cat,
                "status": "ok",
                "basis_aligned": True,
                "basis_warnings": [],
                "house": house_val,
                "house_cell": house_cell,
                "consensus": cons_f,
                "consensus_raw": cons_raw_f,
                "scale_factor": scale_factor,
                "diff_abs": diff_abs,
                "diff_pct": diff_pct,
                "diff_bp": diff_bp,
                "comparison_mode": metric_mode,
                "threshold": threshold_desc,
                "exceeds_threshold": exceeds,
                "rationale": rationale,
                "missing_rationale": missing_rat,
                "source_type": str(item.get("source_type") or data.get("source_type") or "Market Consensus"),
            }
        )

    # Guard against mixing per-share (每股) and per-ADS (每 ADS) EPS across quarterly vs annual rows:
    # when both bases appear, assign distinct metric keys & labels so they render as two separate rows/series.
    eps_bases_seen = {
        r["share_basis"]
        for r in diff_rows
        if r.get("share_basis") in ("ads", "ordinary")
    }
    eps_basis_split = len(eps_bases_seen) > 1
    if eps_basis_split:
        for r in diff_rows:
            sb = r.get("share_basis")
            if sb not in ("ads", "ordinary"):
                continue
            dil = r.get("eps_dilution")
            if dil == "basic":
                dil_prefix, dil_label = "basic", "Basic"
            elif dil == "diluted":
                dil_prefix, dil_label = "diluted", "Diluted"
            else:
                if sb == "ads":
                    r["metric_key"] = "eps_ads_unspecified"
                    r["metric"] = _format_eps_metric_with_unit("EPADS（口径待核实）", "每 ADS")
                else:
                    r["metric_key"] = "eps_ordinary_unspecified"
                    r["metric"] = _format_eps_metric_with_unit("EPS（口径待核实）", "每股")
                continue
            if sb == "ads":
                r["metric_key"] = f"{dil_prefix}_eps_ads"
                r["metric"] = _format_eps_metric_with_unit(f"{dil_label} EPADS", "每 ADS")
            elif sb == "ordinary":
                r["metric_key"] = f"{dil_prefix}_eps_ordinary"
                r["metric"] = _format_eps_metric_with_unit(f"{dil_label} EPS", "每股")

    model_basis_unconfirmed = m_basis_status in ("unknown", "conflict")
    all_unaligned = bool(diff_rows) and (unaligned_count == len(diff_rows))
    overall_aligned = (len(basis_warnings) == 0) and (unaligned_count == 0) and (not model_basis_unconfirmed)
    report = {
        "schema_version": 1,
        "status": "missing_evidence" if (all_unaligned or model_basis_unconfirmed) else "ok",
        "ticker": ticker.strip().upper(),
        "model_path": str(mpath),
        "model_sha256": model_sha,
        "consensus_source": cpath_str or data.get("source_type") or "inline",
        "as_of_date": data.get("as_of_date") or data.get("fetched_at"),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "basis_alignment": {
            "aligned": overall_aligned,
            "checks": checks,
            "warnings": basis_warnings,
            "unaligned_count": unaligned_count,
            "eps_basis_split": eps_basis_split,
            "eps_share_bases": sorted(eps_bases_seen),
        },
        "thresholds": eff_thresholds,
        "items": diff_rows,
        "exceeds_count": exceeds_count,
        "missing_rationale_count": missing_rationale_count,
        "unaligned_count": unaligned_count,
    }

    json_out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Render Markdown table with explicit Unit column (making 每股 vs 每 ADS explicit)
    lines = [
        f"# House vs Consensus Diff ({ticker.strip().upper()})",
        "",
        f"- **Model**: `{mpath.name}` (`sha256: {model_sha}`)",
        f"- **model_sha256**: `{model_sha}`",
        f"- **Basis alignment**: {'ALIGNED' if overall_aligned else 'UNALIGNED (missing_evidence): ' + '; '.join(basis_warnings or ['item-level basis mismatch'])}",
        f"- **Exceeds threshold**: {exceeds_count} | **Missing rationale**: {missing_rationale_count} | **Unaligned (missing_evidence)**: {unaligned_count}",
    ]
    if eps_basis_split:
        lines.append(
            "- **每股收益口径说明**：季度与年度每股收益存在不同股本口径，已按「每股」与「每 ADS」拆分为两行分别列示，不混用单位。"
        )
    lines.extend(
        [
            "",
            "| Period | Metric | Unit | House | Consensus | Diff | Threshold | Flag | Rationale |",
            "|---|---|---|---:|---:|---:|---|---|---|",
        ]
    )
    for row in diff_rows:
        h_s = f"{row['house']:,.2f}" if row["house"] is not None else "N/A"
        c_s = f"{row['consensus']:,.2f}"
        u_s = str(row.get("unit") or "-")
        if not row.get("basis_aligned", True):
            d_s = "N/A"
            flag = "MISSING_EVIDENCE (UNALIGNED)"
        elif row["comparison_mode"] == "bp" and row["diff_bp"] is not None:
            d_s = f"{row['diff_bp']:+.0f}bp"
            flag = "EXCEEDS" if row["exceeds_threshold"] else "OK"
        elif row["diff_pct"] is not None:
            d_s = f"{row['diff_pct'] * 100:+.1f}%"
            flag = "EXCEEDS" if row["exceeds_threshold"] else "OK"
        else:
            d_s = "N/A"
            flag = "EXCEEDS" if row["exceeds_threshold"] else "OK"
        rat_s = row["rationale"] or ("*(missing rationale)*" if row["missing_rationale"] else "-")
        if not row["rationale"] and row.get("status") == "missing_evidence" and row.get("basis_warnings"):
            # Say why the item is unverified where the analyst reads the table.
            rat_s = "; ".join(str(w) for w in row["basis_warnings"]).replace("|", "/")
        lines.append(
            f"| {row['period']} | {row['metric']} | {u_s} | {h_s} | {c_s} | {d_s} | {row['threshold']} | {flag} | {rat_s} |"
        )
    md_out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Consensus snapshot writer and diff tool (modeling v2 §5.2).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_snap = sub.add_parser("write-snapshot", help="Write consensus snapshot ONLY to isolated consensus sheet")
    p_snap.add_argument("--model", required=True)
    p_snap.add_argument("--ticker", default=None, help="Target company ticker for selecting the Model sheet in multi-company workbooks")
    p_snap.add_argument("--consensus", required=True)
    p_snap.add_argument("--sheet", default="vs Consensus")
    p_snap.add_argument("--coord-map", default=None, help="Optional coord_map.json to register written cells")
    p_snap.add_argument("--run-id", default=None, help="Optional workflow run_id for modeling lock verification")
    p_snap.add_argument("--skip-recalc", action="store_true", help="Skip LibreOffice recalculation after writing snapshot")
    p_snap.add_argument("--recalc-timeout", type=int, default=120, help="LibreOffice recalculation timeout in seconds")

    p_diff = sub.add_parser("diff", help="Generate <R>/model_dump/consensus-diff.{json,md}")
    p_diff.add_argument("--model", required=True)
    p_diff.add_argument("--ticker", required=True)
    p_diff.add_argument("--research-dir", required=True)
    p_diff.add_argument("--consensus", default=None)
    p_diff.add_argument("--thresholds", default=None, help="JSON string or file path for threshold overrides")

    args = parser.parse_args(argv)
    if args.cmd == "write-snapshot":
        cdata = json.loads(Path(args.consensus).read_text(encoding="utf-8"))
        try:
            res = write_consensus_snapshot(
                model_path=args.model,
                consensus_data=cdata,
                ticker=args.ticker,
                sheet_name=args.sheet,
                coord_map_path=args.coord_map,
                run_id=args.run_id,
                skip_recalc=args.skip_recalc,
                recalc_timeout=args.recalc_timeout,
            )
        except ValueError as exc:
            print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 1
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "diff":
        thr = None
        if args.thresholds:
            tp = Path(args.thresholds)
            thr = json.loads(tp.read_text(encoding="utf-8")) if tp.is_file() else json.loads(args.thresholds)
        res = compute_consensus_diff(
            model_path=args.model,
            ticker=args.ticker,
            research_dir=args.research_dir,
            consensus_path=args.consensus,
            thresholds=thr,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
