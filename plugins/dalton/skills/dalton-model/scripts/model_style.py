#!/usr/bin/env python3
"""Mechanical Excel style helpers, workbook style profiler, parts-diff, and lineage recorder.

Standalone script (stdlib + openpyxl + lxml only) runnable inside a sandbox with
``python -I`` or imported by model build/update scripts.

Provides only mechanical utilities (no rigid cell-role or business-rule judgments):
- Default Dalton financial modeling style constants and cell styling helpers
- Adjacent period column style cloning (including protection, skipping MergedCell)
- Existing workbook style profile extraction (with fallback to defaults)
- Read-only OOXML package parts diff (``parts-diff``) to detect dropped media,
  drawings, charts, external links, ``<extLst>`` / x14 conditional formatting,
  data validations, and sparklines
- Knowledge-layer period string normalization (e.g. ``2026E`` -> ``FY2026``)
- Plain bookkeeping record helper for ``model_lineage.json``

CLI usage:
    python model_style.py profile <workbook.xlsx> [--out style_profile.json]
    python model_style.py parts-diff <orig.xlsx> <new.xlsx> [--out parts_diff.json]
    python model_style.py fix-view <in.xlsx> --out <out.xlsx> [--sheets SHEET1,SHEET2]
    python model_style.py lineage --file <model_lineage.json> --output <out.xlsx> [--baseline <base.xlsx>] [--profile <profile.json>]
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import colorsys
import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import sys
from typing import Any
import zipfile

from lxml import etree
import openpyxl
from openpyxl.cell.cell import MergedCell
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import column_index_from_string, get_column_letter
from openpyxl.worksheet.views import Pane, Selection, SheetView

# ---------------------------------------------------------------------------
# 1. Default Style Constants (used when building from scratch or as fallback)
# ---------------------------------------------------------------------------

FONT_EN = "Arial"
FONT_ZH = "等线"
FONT_SIZE = 8

HEADER_FILL = "3366FF"
HEADER_FONT = "FFFFFF"

ACTUAL_FONT = "0000FF"

HIST_EST_FONT = "0000FF"
HIST_EST_FILL_GRAY = "EDEDED"
HIST_EST_FILL_YELLOW = "FFFFC8"

FORMULA_FONT = "000000"
TOTAL_BOLD = True
LINK_FONT = "008000"

ASSUMP_FONT = "0000FF"
ASSUMP_FILL = "FFFFC8"
ASSUMP_BORDER = "hair"

RATIO_ITALIC = True

SEC_REPORT_FILL = "99CCFF"
SEC_SEGMENT_FILL = "993300"
SEC_SEGMENT_FONT = "FFFFFF"
SEC_SUBMODEL_FILL = "FFCC99"

SOURCE_NOTE_FONT = "FF0000"
TARGET_PRICE_FONT = "C00000"

# Standard number formats
FMT_INT = r"_(#,##0_);\(#,##0\);_(?\-?_);@"
FMT_DEC1 = r"_(#,##0.0_);\(#,##0.0\);_(?\-?_);@"
FMT_DEC2 = r"_(#,##0.00_);\(#,##0.00\);_(?\-?_);@"
FMT_PCT = "0.0%"
FMT_PCT2 = "0.00%"
FMT_PP = '#,##0.0" pp"'
FMT_MULT = '#,##0.0" x"'
FMT_YM = 'yy"年"m"月"'

# Default column widths
DEFAULT_INDENT_COL_WIDTHS = (2.0, 2.0, 2.0)
DEFAULT_LABEL_COL_WIDTH = 28.0
DEFAULT_PERIOD_COL_WIDTH = 8.5
DEFAULT_SPACER_COL_WIDTH = 1.2

ALLOWED_DEFAULT_FONTS: tuple[str, ...] = (FONT_EN, FONT_ZH)

# OOXML namespaces & parsing constants
_SML_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_DOC_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_X14_NS = "http://schemas.microsoft.com/office/spreadsheetml/2009/9/main"
_DRAWING_MAIN_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_XML_PARSER = etree.XMLParser(resolve_entities=False, no_network=True)
_THEME_SLOTS = (
    "lt1", "dk1", "lt2", "dk2",
    "accent1", "accent2", "accent3", "accent4", "accent5", "accent6",
    "hlink", "folHlink",
)
_DEFAULT_THEME_PALETTE: dict[int, str] = {
    0: "FFFFFF", 1: "000000", 2: "E7E6E6", 3: "44546A",
    4: "4472C4", 5: "ED7D31", 6: "A5A5A5", 7: "FFC000",
    8: "5B9BD5", 9: "70AD47", 10: "0563C1", 11: "954F72",
}
_INDEXED_COLORS: dict[int, str | None] = {
    0: "000000", 1: "FFFFFF", 2: "FF0000", 3: "00FF00", 4: "0000FF",
    5: "FFFF00", 8: "000000", 9: "FFFFFF", 10: "FF0000", 12: "0000FF",
    17: "008000", 22: "C0C0C0", 23: "808080", 64: None, 65: None,
}
_KNOWN_SECTION_FILL_TO_ROLE: dict[str, str] = {
    SEC_REPORT_FILL: "sec_report",
    SEC_SEGMENT_FILL: "sec_segment",
    SEC_SUBMODEL_FILL: "sec_submodel",
}

_HEX6_RE = re.compile(r"^[0-9A-F]{6}$")
_HEX8_RE = re.compile(r"^[0-9A-F]{8}$")
_ZH_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")

# Knowledge-layer period normalization patterns
_CAGR_DELTA_RE = re.compile(
    r"(?:\bCAGR\b|\bYoY\b|\bQoQ\b|\bMoM\b|\bvs\.?\b|\bChg\b|\bDiff\b|Δ|同比|环比)",
    re.IGNORECASE,
)
_Q_FIRST_RE = re.compile(r"^\s*Q?([1-4])Q\s*['\-/\s]?(\d{2}|\d{4})\s*([AEFP])?\s*$", re.IGNORECASE)
_Q_PREFIX_RE = re.compile(r"^\s*Q([1-4])\s*['\-/\s]?(\d{2}|\d{4})\s*([AEFP])?\s*$", re.IGNORECASE)
_Y_FIRST_Q_RE = re.compile(r"^\s*(?:FY|CY)?\s*(\d{2}|\d{4})\s*['\-/\s]?Q([1-4])\s*([AEFP])?\s*$", re.IGNORECASE)
_ANNUAL_RE = re.compile(r"^\s*(?:FY|CY)?\s*'?((?:19|20)\d{2}|\d{2})\s*([AEFP])?\s*$", re.IGNORECASE)


_CELL_REF_RE = re.compile(r"^\$?([A-Za-z]{1,3})\$?(\d+)$")


def _iter_stored_cells(ws: Any) -> list[tuple[int, int, Any]]:
    """Iterate only cells actually stored in an openpyxl worksheet (avoids sparse explosion)."""
    raw = getattr(ws, "_cells", None)
    if isinstance(raw, dict):
        return [(r, c, cell) for (r, c), cell in sorted(raw.items())]
    out: list[tuple[int, int, Any]] = []
    for row in ws.iter_rows():
        for cell in row:
            out.append((cell.row, cell.column, cell))
    return out


def _get_stored_cell(ws: Any, row: int, col: int) -> Any | None:
    """Look up ``(row, col)`` strictly from stored cells without creating an empty cell."""
    raw = getattr(ws, "_cells", None)
    if isinstance(raw, dict):
        return raw.get((row, col))
    return ws.cell(row, col)


def _cell_has_value(cell: Any | None) -> bool:
    if cell is None:
        return False
    val = cell.value
    return val is not None and not (isinstance(val, str) and not val.strip())


def _group_stored_cells_by_row(ws: Any) -> dict[int, dict[int, Any]]:
    by_row: dict[int, dict[int, Any]] = defaultdict(dict)
    for r_idx, c_idx, cell in _iter_stored_cells(ws):
        by_row[r_idx][c_idx] = cell
    return by_row


def find_section_end_col(
    ws: Any,
    row: int | None = None,
    *,
    structure: dict[str, Any] | None = None,
) -> int:
    """Return the rightmost 1-based column for a section row on ``ws``.

    - When ``ws`` has a horizontal period header row (period axis), returns the rightmost
      non-empty column on that header row.
    - Otherwise, finds the contiguous non-empty row block containing ``row`` (or the first
      non-empty block on ``ws`` when ``row`` is omitted) bounded by blank separator rows,
      and returns the rightmost non-empty column within that block.
    Reads only stored cells (sparse-safe).
    """
    info = structure if structure is not None else _detect_sheet_period_structure(ws)
    hdr_last = info.get("header_last_col")
    if info.get("header_row") is not None and isinstance(hdr_last, int) and hdr_last > 0:
        return hdr_last

    non_empty_cols_by_row: dict[int, int] = {}
    for r_idx, c_idx, cell in _iter_stored_cells(ws):
        if _cell_has_value(cell):
            prev = non_empty_cols_by_row.get(r_idx, 0)
            if c_idx > prev:
                non_empty_cols_by_row[r_idx] = c_idx
    if not non_empty_cols_by_row:
        return 0

    sorted_rows = sorted(non_empty_cols_by_row)
    blocks: list[tuple[int, int, int]] = []
    b_start = sorted_rows[0]
    b_end = sorted_rows[0]
    b_max_c = non_empty_cols_by_row[b_start]
    for r_idx in sorted_rows[1:]:
        if r_idx == b_end + 1:
            b_end = r_idx
            if non_empty_cols_by_row[r_idx] > b_max_c:
                b_max_c = non_empty_cols_by_row[r_idx]
        else:
            blocks.append((b_start, b_end, b_max_c))
            b_start = r_idx
            b_end = r_idx
            b_max_c = non_empty_cols_by_row[r_idx]
    blocks.append((b_start, b_end, b_max_c))

    if row is not None:
        for b_start, b_end, b_max_c in blocks:
            if b_start <= row <= b_end:
                return b_max_c
    return blocks[0][2]


def find_last_data_col(ws: Any, *, row: int | None = None) -> int:
    """Alias for ``find_section_end_col`` (sparse-safe table right boundary)."""
    return find_section_end_col(ws, row=row)


# ---------------------------------------------------------------------------
# 1b. Freeze Panes & Sheet View Helpers
# ---------------------------------------------------------------------------


def _has_frozen_pane(ws: Any) -> bool:
    """Return True iff the worksheet's primary view carries a frozen pane."""
    views = getattr(ws, "views", None)
    sheet_views = getattr(views, "sheetView", None) if views is not None else None
    if not sheet_views:
        return False
    pane = getattr(sheet_views[0], "pane", None)
    if pane is None:
        return False
    return getattr(pane, "state", None) in ("frozen", "frozenSplit")


def read_freeze_splits(ws: Any) -> tuple[int, int]:
    """Read frozen pane ``(x_split, y_split)`` from ``sheetView.pane``.

    Uses ``pane.xSplit`` and ``pane.ySplit`` when ``pane.state`` is ``"frozen"``
    or ``"frozenSplit"`` instead of ``ws.freeze_panes`` (which in openpyxl reads
    ``pane.topLeftCell``, the scrolled viewport position).
    """
    views = getattr(ws, "views", None)
    sheet_views = getattr(views, "sheetView", None) if views is not None else None
    if not sheet_views:
        return (0, 0)
    pane = getattr(sheet_views[0], "pane", None)
    if pane is None:
        return (0, 0)
    state = getattr(pane, "state", None)
    if state not in ("frozen", "frozenSplit"):
        return (0, 0)
    try:
        xs = max(0, int(float(pane.xSplit or 0)))
    except (TypeError, ValueError):
        xs = 0
    try:
        ys = max(0, int(float(pane.ySplit or 0)))
    except (TypeError, ValueError):
        ys = 0
    return (xs, ys)


def splits_to_freeze_cell(x_split: int, y_split: int) -> str | None:
    """Convert ``(x_split, y_split)`` counts to an A1 freeze cell (e.g. ``(4, 1)`` -> ``"E2"``)."""
    xs = max(0, int(x_split or 0))
    ys = max(0, int(y_split or 0))
    if xs == 0 and ys == 0:
        return None
    return f"{get_column_letter(xs + 1)}{ys + 1}"


def freeze_cell_to_splits(cell_ref: str | None) -> tuple[int, int]:
    """Convert an A1 freeze cell coordinate (e.g. ``"E2"``) into ``(x_split, y_split)``."""
    if not cell_ref:
        return (0, 0)
    m = _CELL_REF_RE.match(str(cell_ref).strip())
    if not m:
        return (0, 0)
    col_idx = column_index_from_string(m.group(1).upper())
    row_idx = int(m.group(2))
    return (max(0, col_idx - 1), max(0, row_idx - 1))


def read_freeze_panes(ws: Any) -> str | None:
    """Return the freeze-line A1 coordinate (e.g. ``"E2"``) derived from ``xSplit`` / ``ySplit``."""
    xs, ys = read_freeze_splits(ws)
    return splits_to_freeze_cell(xs, ys)


def _parse_period_header_kind(raw_label: Any) -> tuple[str, bool] | None:
    """Return ``(kind, is_forecast)`` where ``kind`` is ``"quarter"`` or ``"annual"``, or ``None``."""
    if raw_label is None or isinstance(raw_label, bool):
        return None
    if isinstance(raw_label, (int, float)):
        if float(raw_label).is_integer() and 1990 <= int(raw_label) <= 2100:
            return ("annual", False)
        return None
    text = " ".join(str(raw_label).strip().split())
    if not text or _CAGR_DELTA_RE.search(text):
        return None
    for rx in (_Q_FIRST_RE, _Q_PREFIX_RE, _Y_FIRST_Q_RE):
        m = rx.match(text)
        if m:
            suf = (m.group(3) or "").upper()
            return ("quarter", suf in ("E", "F", "P"))
    m = _ANNUAL_RE.match(text)
    if m:
        yr_str = m.group(1)
        suf = (m.group(2) or "").upper()
        if len(yr_str) == 2 and not (text.upper().startswith(("FY", "CY")) or suf):
            return None
        yr = _expand_year(yr_str)
        if 1990 <= yr <= 2100:
            return ("annual", suf in ("E", "F", "P"))
    return None


def _collect_hidden_cols(ws: Any) -> set[int]:
    hidden: set[int] = set()
    for col_key, dim in ws.column_dimensions.items():
        if not getattr(dim, "hidden", False):
            continue
        c_min = getattr(dim, "min", None)
        c_max = getattr(dim, "max", None)
        if c_min is not None and c_max is not None:
            for ci in range(int(c_min), min(int(c_max), int(c_min) + 500) + 1):
                hidden.add(ci)
        else:
            try:
                hidden.add(column_index_from_string(str(col_key)))
            except Exception:
                pass
    return hidden


def _detect_sheet_period_structure(ws: Any) -> dict[str, Any]:
    """Inspect a worksheet's header row, label column count, and quarterly/annual columns.

    Reads strictly from stored cells (sparse-safe; never calls ``ws.cell``).
    """
    by_row = _group_stored_cells_by_row(ws)
    header_row: int | None = None
    best_hits = 0
    for r in sorted(r_i for r_i in by_row if 1 <= r_i <= 5):
        hits = sum(
            1
            for cell in by_row[r].values()
            if _parse_period_header_kind(cell.value) is not None
        )
        if hits > best_hits:
            best_hits = hits
            header_row = r

    period_cols: list[int] = []
    quarter_cols: list[tuple[int, bool]] = []
    annual_cols: list[tuple[int, bool]] = []
    header_last_col: int | None = None
    if header_row is not None and best_hits > 0:
        row_cells = by_row.get(header_row) or {}
        for c in sorted(row_cells):
            cell = row_cells[c]
            if _cell_has_value(cell):
                header_last_col = c
            parsed = _parse_period_header_kind(cell.value)
            if parsed is None:
                continue
            kind, is_fc = parsed
            period_cols.append(c)
            if kind == "quarter":
                quarter_cols.append((c, is_fc))
            else:
                annual_cols.append((c, is_fc))

    is_horizontal_period_table = len(period_cols) >= 2 and min(period_cols) >= 2
    label_col_count = (min(period_cols) - 1) if is_horizontal_period_table else None
    struct: dict[str, Any] = {
        "header_row": header_row if is_horizontal_period_table else None,
        "header_last_col": header_last_col if is_horizontal_period_table else None,
        "label_col_count": label_col_count,
        "period_cols": period_cols,
        "quarter_cols": quarter_cols,
        "annual_cols": annual_cols,
        "hidden_cols": _collect_hidden_cols(ws),
    }
    struct["last_data_col"] = find_section_end_col(ws, structure=struct)
    return struct


def compute_view_scroll_cells(
    ws: Any,
    x_split: int,
    y_split: int,
    *,
    structure: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Compute ``(top_left_cell, active_cell)`` for a frozen worksheet view.

    Follows ``format-spec.md``: row is the first row below the freeze line
    (``y_split + 1``); column sits near the most recent quarter when quarterly
    columns exist past the freeze line, otherwise starts at ``x_split + 1``.
    """
    xs = max(0, int(x_split or 0))
    ys = max(0, int(y_split or 0))
    orig_col = xs + 1
    orig_row = ys + 1

    info = structure if structure is not None else _detect_sheet_period_structure(ws)
    hidden_cols: set[int] = info.get("hidden_cols") or set()
    q_cols = [(c, is_fc) for c, is_fc in (info.get("quarter_cols") or []) if c >= orig_col]

    if q_cols:
        first_q_col = q_cols[0][0]
        hist_q = [c for c, is_fc in q_cols if not is_fc]
        if hist_q:
            anchor_q_col = hist_q[-1]
        else:
            anchor_q_col = q_cols[0][0]
        scroll_col = max(orig_col, first_q_col, anchor_q_col - 2)
        active_col = max(scroll_col, anchor_q_col)
    else:
        scroll_col = orig_col
        active_col = orig_col

    last_col = max(int(info.get("last_data_col") or orig_col), active_col)
    while scroll_col in hidden_cols and scroll_col < last_col:
        scroll_col += 1
    if active_col < scroll_col:
        active_col = scroll_col
    while active_col in hidden_cols and active_col < last_col:
        active_col += 1

    top_left = f"{get_column_letter(scroll_col)}{orig_row}"
    active = f"{get_column_letter(active_col)}{orig_row}"
    return top_left, active


def set_freeze_panes(
    ws: Any,
    freeze_cell: str | None = None,
    *,
    x_split: int | None = None,
    y_split: int | None = None,
    top_left_cell: str | None = None,
    active_cell: str | None = None,
    auto_scroll_recent_quarter: bool = False,
) -> dict[str, Any]:
    """Set worksheet freeze line and viewport scroll position cleanly.

    Preserves only ``(x_split, y_split)`` as the freeze line and writes
    ``topLeftCell`` and active cell selection independently.
    """
    if x_split is not None or y_split is not None:
        xs = max(0, int(x_split or 0))
        ys = max(0, int(y_split or 0))
    elif freeze_cell is not None:
        xs, ys = freeze_cell_to_splits(freeze_cell)
    else:
        xs, ys = read_freeze_splits(ws)

    orig_col = xs + 1
    orig_row = ys + 1

    if top_left_cell is not None:
        tl_m = _CELL_REF_RE.match(str(top_left_cell).strip())
        if tl_m:
            tl_c = max(orig_col, column_index_from_string(tl_m.group(1).upper()))
            tl_r = max(orig_row, int(tl_m.group(2)))
        else:
            tl_c, tl_r = orig_col, orig_row
        tl_str = f"{get_column_letter(tl_c)}{tl_r}"
        act_str = tl_str
    elif auto_scroll_recent_quarter:
        tl_str, act_str = compute_view_scroll_cells(ws, xs, ys)
    else:
        tl_str = f"{get_column_letter(orig_col)}{orig_row}"
        act_str = tl_str

    if active_cell is not None:
        ac_m = _CELL_REF_RE.match(str(active_cell).strip())
        if ac_m:
            ac_c = max(orig_col, column_index_from_string(ac_m.group(1).upper()))
            ac_r = max(orig_row, int(ac_m.group(2)))
            act_str = f"{get_column_letter(ac_c)}{ac_r}"

    if not ws.views.sheetView:
        ws.views.sheetView.append(SheetView())
    sv = ws.views.sheetView[0]
    sv.topLeftCell = "A1"

    if xs == 0 and ys == 0:
        sv.pane = None
        sv.selection = [Selection(activeCell=act_str, sqref=act_str)]
    elif xs > 0 and ys > 0:
        sv.pane = Pane(
            xSplit=xs,
            ySplit=ys,
            topLeftCell=tl_str,
            activePane="bottomRight",
            state="frozen",
        )
        sv.selection = [
            Selection(pane="topRight"),
            Selection(pane="bottomLeft"),
            Selection(pane="bottomRight", activeCell=act_str, sqref=act_str),
        ]
    elif xs > 0:
        sv.pane = Pane(
            xSplit=xs,
            topLeftCell=tl_str,
            activePane="topRight",
            state="frozen",
        )
        sv.selection = [
            Selection(pane="topRight", activeCell=act_str, sqref=act_str),
        ]
    else:
        sv.pane = Pane(
            ySplit=ys,
            topLeftCell=tl_str,
            activePane="bottomLeft",
            state="frozen",
        )
        sv.selection = [
            Selection(pane="bottomLeft", activeCell=act_str, sqref=act_str),
        ]

    return {
        "x_split": xs,
        "y_split": ys,
        "freeze_cell": splits_to_freeze_cell(xs, ys),
        "top_left_cell": tl_str,
        "active_cell": act_str,
    }


def patch_sheet_view_xml(
    sheet_root: etree._Element,
    x_split: int,
    y_split: int,
    top_left_cell: str,
    active_cell: str | None = None,
) -> bool:
    """Surgically update ``<sheetViews>/<sheetView>`` pane & selection in worksheet XML.

    Preserves all existing ``<sheetView>`` attributes (``showGridLines``, ``tabSelected``,
    ``zoomScale``, ``workbookViewId``, etc.) and all other worksheet XML elements.
    """
    xs = max(0, int(x_split or 0))
    ys = max(0, int(y_split or 0))
    orig_col = xs + 1
    orig_row = ys + 1

    tl_m = _CELL_REF_RE.match(str(top_left_cell).strip()) if top_left_cell else None
    if tl_m:
        tl_c = max(orig_col, column_index_from_string(tl_m.group(1).upper()))
        tl_r = max(orig_row, int(tl_m.group(2)))
    else:
        tl_c, tl_r = orig_col, orig_row
    tl_str = f"{get_column_letter(tl_c)}{tl_r}"

    ac_m = _CELL_REF_RE.match(str(active_cell).strip()) if active_cell else None
    if ac_m:
        ac_c = max(orig_col, column_index_from_string(ac_m.group(1).upper()))
        ac_r = max(orig_row, int(ac_m.group(2)))
        act_str = f"{get_column_letter(ac_c)}{ac_r}"
    else:
        act_str = tl_str

    sheet_views = sheet_root.find(f"{{{_SML_NS}}}sheetViews")
    if sheet_views is None:
        sheet_views = etree.Element(f"{{{_SML_NS}}}sheetViews")
        # Insert after sheetPr/dimension if present, before sheetFormatPr/cols/sheetData
        insert_idx = 0
        before_tags = {f"{{{_SML_NS}}}sheetPr", f"{{{_SML_NS}}}dimension"}
        for idx, child in enumerate(sheet_root):
            if child.tag in before_tags:
                insert_idx = idx + 1
        sheet_root.insert(insert_idx, sheet_views)

    sv = sheet_views.find(f"{{{_SML_NS}}}sheetView")
    if sv is None:
        sv = etree.SubElement(sheet_views, f"{{{_SML_NS}}}sheetView", workbookViewId="0")

    sv.set("topLeftCell", "A1")

    # Remove old <pane> and <selection> children while preserving <pivotSelection>/<extLst>
    for old in list(sv):
        if old.tag in (f"{{{_SML_NS}}}pane", f"{{{_SML_NS}}}selection"):
            sv.remove(old)

    new_children: list[etree._Element] = []
    if xs == 0 and ys == 0:
        new_children.append(
            etree.Element(f"{{{_SML_NS}}}selection", activeCell=act_str, sqref=act_str)
        )
    elif xs > 0 and ys > 0:
        new_children.append(
            etree.Element(
                f"{{{_SML_NS}}}pane",
                xSplit=str(xs),
                ySplit=str(ys),
                topLeftCell=tl_str,
                activePane="bottomRight",
                state="frozen",
            )
        )
        new_children.append(etree.Element(f"{{{_SML_NS}}}selection", pane="topRight"))
        new_children.append(etree.Element(f"{{{_SML_NS}}}selection", pane="bottomLeft"))
        new_children.append(
            etree.Element(
                f"{{{_SML_NS}}}selection",
                pane="bottomRight",
                activeCell=act_str,
                sqref=act_str,
            )
        )
    elif xs > 0:
        new_children.append(
            etree.Element(
                f"{{{_SML_NS}}}pane",
                xSplit=str(xs),
                topLeftCell=tl_str,
                activePane="topRight",
                state="frozen",
            )
        )
        new_children.append(
            etree.Element(
                f"{{{_SML_NS}}}selection",
                pane="topRight",
                activeCell=act_str,
                sqref=act_str,
            )
        )
    else:
        new_children.append(
            etree.Element(
                f"{{{_SML_NS}}}pane",
                ySplit=str(ys),
                topLeftCell=tl_str,
                activePane="bottomLeft",
                state="frozen",
            )
        )
        new_children.append(
            etree.Element(
                f"{{{_SML_NS}}}selection",
                pane="bottomLeft",
                activeCell=act_str,
                sqref=act_str,
            )
        )

    for idx, elem in enumerate(new_children):
        sv.insert(idx, elem)
    return True


# ---------------------------------------------------------------------------
# 2. Color Resolution (Theme + Tint -> RGB)
# ---------------------------------------------------------------------------


def apply_tint(rgb_hex: str, tint: float) -> str:
    """Apply OOXML tint adjustment to a 6-digit uppercase RGB hex string."""
    if not tint or abs(tint) < 1e-9:
        return rgb_hex.upper()
    r = int(rgb_hex[0:2], 16) / 255.0
    g = int(rgb_hex[2:4], 16) / 255.0
    b = int(rgb_hex[4:6], 16) / 255.0
    h, l_val, s = colorsys.rgb_to_hls(r, g, b)
    l_val = l_val * (1.0 + tint) if tint < 0.0 else l_val * (1.0 - tint) + tint
    l_val = max(0.0, min(1.0, l_val))
    r2, g2, b2 = colorsys.hls_to_rgb(h, l_val, s)
    return f"{round(r2 * 255):02X}{round(g2 * 255):02X}{round(b2 * 255):02X}"


def extract_theme_palette(xlsx_path: str | Path) -> dict[int, str]:
    """Read ``xl/theme/theme1.xml`` ``<a:clrScheme>`` into ``{theme_idx: RGB}``."""
    palette = dict(_DEFAULT_THEME_PALETTE)
    path = Path(xlsx_path)
    if not path.is_file():
        return palette
    try:
        with zipfile.ZipFile(path, "r") as zf:
            if "xl/theme/theme1.xml" not in zf.namelist():
                return palette
            root = etree.fromstring(zf.read("xl/theme/theme1.xml"), _XML_PARSER)
    except Exception:
        return palette

    clr_scheme = root.find(f".//{{{_DRAWING_MAIN_NS}}}clrScheme")
    if clr_scheme is None:
        return palette

    for idx, slot in enumerate(_THEME_SLOTS):
        el = clr_scheme.find(f"{{{_DRAWING_MAIN_NS}}}{slot}")
        if el is None:
            continue
        srgb = el.find(f"{{{_DRAWING_MAIN_NS}}}srgbClr")
        if srgb is not None and srgb.get("val"):
            val = srgb.get("val", "").strip().upper()
            if _HEX6_RE.match(val):
                palette[idx] = val
                continue
        sys_clr = el.find(f"{{{_DRAWING_MAIN_NS}}}sysClr")
        if sys_clr is not None:
            val = (sys_clr.get("lastClr") or "").strip().upper()
            if _HEX6_RE.match(val):
                palette[idx] = val
    return palette


def resolve_color_rgb(
    color: Any,
    palette: dict[int, str] | None = None,
    *,
    is_fill: bool = False,
) -> str | None:
    """Resolve an openpyxl ``Color`` object (rgb / theme+tint / indexed) to 6-hex RGB."""
    if color is None:
        return None
    ctype = getattr(color, "type", None)
    if ctype == "rgb":
        raw = getattr(color, "rgb", None)
        if not isinstance(raw, str):
            return None
        s = raw.strip().upper()
        if is_fill and s == "00000000":
            return None
        if _HEX6_RE.match(s):
            return s
        if _HEX8_RE.match(s):
            return s[2:]
        return None
    if ctype == "theme":
        theme_idx = getattr(color, "theme", None)
        if not isinstance(theme_idx, int):
            return None
        pal = palette if palette is not None else _DEFAULT_THEME_PALETTE
        base = pal.get(theme_idx)
        if base is None:
            return None
        tint = float(getattr(color, "tint", 0.0) or 0.0)
        return apply_tint(base, tint)
    if ctype == "indexed":
        idx = getattr(color, "indexed", None)
        return _INDEXED_COLORS.get(idx) if isinstance(idx, int) else None
    return None


def get_cell_font_rgb(cell: Any, palette: dict[int, str] | None = None) -> str:
    """Return resolved 6-hex font RGB, treating unset/automatic as ``000000``."""
    font = getattr(cell, "font", None)
    if font is None or font.color is None:
        return FORMULA_FONT
    resolved = resolve_color_rgb(font.color, palette, is_fill=False)
    return resolved if resolved is not None else FORMULA_FONT


def get_cell_fill_rgb(cell: Any, palette: dict[int, str] | None = None) -> str | None:
    """Return resolved 6-hex fill RGB for solid fills, or ``None`` if no fill."""
    fill = getattr(cell, "fill", None)
    if fill is None or not getattr(fill, "fill_type", None) or fill.fill_type == "none":
        return None
    return resolve_color_rgb(getattr(fill, "fgColor", None), palette, is_fill=True)


# ---------------------------------------------------------------------------
# 3. Knowledge-Layer Period Normalization Helper
# ---------------------------------------------------------------------------


def _expand_year(raw_yr: str) -> int:
    val = int(raw_yr)
    if len(raw_yr) == 4:
        return val
    return 2000 + val if val <= 79 else 1900 + val


def normalize_period_for_knowledge(raw_label: Any) -> str | None:
    """Convert workbook period header to ``common.schema.json`` period format.

    Examples: ``2026`` / ``2026E`` / ``2026F`` -> ``FY2026``;
    ``4Q26E`` / ``2026Q4E`` -> ``4Q26``; ``CAGR 25-28E`` -> ``None``.
    """
    if raw_label is None or isinstance(raw_label, bool):
        return None
    if isinstance(raw_label, (int, float)):
        if float(raw_label).is_integer() and 1990 <= int(raw_label) <= 2100:
            return f"FY{int(raw_label)}"
        return None
    text = " ".join(str(raw_label).strip().split())
    if not text or _CAGR_DELTA_RE.search(text):
        return None
    for rx in (_Q_FIRST_RE, _Q_PREFIX_RE):
        m = rx.match(text)
        if m:
            q = int(m.group(1))
            yr = _expand_year(m.group(2))
            return f"{q}Q{yr % 100:02d}"
    m = _Y_FIRST_Q_RE.match(text)
    if m:
        yr = _expand_year(m.group(1))
        q = int(m.group(2))
        return f"{q}Q{yr % 100:02d}"
    m = _ANNUAL_RE.match(text)
    if m:
        yr_str = m.group(1)
        suf = (m.group(2) or "").upper()
        if len(yr_str) == 2 and not (text.upper().startswith(("FY", "CY")) or suf):
            return None
        yr = _expand_year(yr_str)
        if 1990 <= yr <= 2100:
            return f"FY{yr}"
    return None


# ---------------------------------------------------------------------------
# 4. Default Style Profile & Existing Workbook Style Profiler
# ---------------------------------------------------------------------------


def _default_section_styles() -> dict[str, dict[str, str]]:
    return {
        "sec_report": {"fill_color": SEC_REPORT_FILL, "font_color": FORMULA_FONT},
        "sec_segment": {"fill_color": SEC_SEGMENT_FILL, "font_color": SEC_SEGMENT_FONT},
        "sec_submodel": {"fill_color": SEC_SUBMODEL_FILL, "font_color": FORMULA_FONT},
    }


def _build_section_styles_from_observed(
    observed_pairs: list[tuple[str, str]],
) -> dict[str, dict[str, str]]:
    """Map observed column-A section colors to roles ONLY by known default fill match.

    Unrecognized custom section fills are NOT assigned to fixed roles by order;
    they remain in ``section_fills`` and ``blocks`` for the caller to pick explicitly.
    """
    styles = _default_section_styles()
    seen_roles: set[str] = set()
    for fill_rgb, font_rgb in observed_pairs:
        role = _KNOWN_SECTION_FILL_TO_ROLE.get(fill_rgb.upper())
        if role is not None and role not in seen_roles:
            styles[role] = {"fill_color": fill_rgb.upper(), "font_color": font_rgb.upper()}
            seen_roles.add(role)
    return styles


def default_style_profile() -> dict[str, Any]:
    """Return the default style profile (used for new models or profiler fallback)."""
    return {
        "source": "default",
        "workbook_defaults": {
            "dominant_font_en": FONT_EN,
            "dominant_font_zh": FONT_ZH,
            "allowed_fonts": list(ALLOWED_DEFAULT_FONTS),
            "dominant_font_size": float(FONT_SIZE),
            "header_fill": HEADER_FILL,
            "header_font_color": HEADER_FONT,
            "actual_font_color": ACTUAL_FONT,
            "formula_font_color": FORMULA_FONT,
            "link_font_color": LINK_FONT,
            "source_note_font_color": SOURCE_NOTE_FONT,
            "target_price_font_color": TARGET_PRICE_FONT,
            "assumption_style": {
                "font_color": ASSUMP_FONT,
                "fill_color": ASSUMP_FILL,
                "border_style": ASSUMP_BORDER,
            },
            "historical_estimate_fills": [HIST_EST_FILL_GRAY, HIST_EST_FILL_YELLOW],
            "section_fills": [SEC_REPORT_FILL, SEC_SEGMENT_FILL, SEC_SUBMODEL_FILL],
            "section_styles": _default_section_styles(),
            "number_formats": [FMT_INT, FMT_DEC1, FMT_DEC2, FMT_PCT, FMT_PCT2, FMT_PP, FMT_MULT],
            "gridlines_hidden": True,
        },
        "sheet_overrides": {},
    }


def _top_mode(counts: dict[str, int], min_samples: int = 3) -> str | None:
    if not counts or sum(counts.values()) < min_samples:
        return None
    return max(counts.items(), key=lambda kv: kv[1])[0]


def profile_workbook_style(xlsx_path: str | Path) -> dict[str, Any]:
    """Extract observed styles per sheet & block from an existing workbook.

    Iterates only actually stored cells (sparse-safe) and records observed
    dominant English/Chinese fonts, header fill/font, section bar fills/blocks,
    and number formats. Known default section colors map to their corresponding
    roles; unrecognized section fills stay in ``section_fills`` and ``blocks``
    for explicit selection. Falls back cleanly to ``default_style_profile()``
    if the file cannot be read.
    """
    path = Path(xlsx_path)
    if not path.is_file():
        prof = default_style_profile()
        prof["fallback_reason"] = f"file not found: {path}"
        return prof

    try:
        palette = extract_theme_palette(path)
        wb = openpyxl.load_workbook(path, data_only=False)
    except Exception as exc:
        prof = default_style_profile()
        prof["fallback_reason"] = f"failed to read workbook: {exc}"
        return prof

    g_fonts: dict[str, int] = {}
    g_fonts_en: dict[str, int] = {}
    g_fonts_zh: dict[str, int] = {}
    g_sizes: dict[str, int] = {}
    g_fills: dict[str, int] = {}
    g_header_fills: dict[str, int] = {}
    g_header_fonts: dict[str, int] = {}
    g_num_font_colors: dict[str, int] = {}
    g_link_colors: dict[str, int] = {}
    g_assump_fills: dict[str, int] = {}
    g_assump_borders: dict[str, int] = {}
    g_sec_pairs_counts: dict[tuple[str, str], int] = {}
    g_nfmts: set[str] = set()

    sheet_overrides: dict[str, Any] = {}

    for ws in wb.worksheets:
        state = ws.sheet_state or "visible"
        s_fonts: dict[str, int] = {}
        s_fonts_en: dict[str, int] = {}
        s_fonts_zh: dict[str, int] = {}
        s_sizes: dict[str, int] = {}
        s_fills: set[str] = set()
        s_header_fills: dict[str, int] = {}
        s_header_fonts: dict[str, int] = {}
        s_nfmts: set[str] = set()
        s_section_fills: list[str] = []
        s_sec_pairs: list[tuple[str, str]] = []
        blocks: list[dict[str, Any]] = []
        non_empty = 0
        formula_count = 0
        numeric_count = 0

        if state == "visible":
            for r_idx, c_idx, cell in _iter_stored_cells(ws):
                v = cell.value
                if v is None or (isinstance(v, str) and not v.strip()):
                    continue
                non_empty += 1

                fl_rgb = get_cell_fill_rgb(cell, palette)
                fn_rgb = get_cell_font_rgb(cell, palette)

                if c_idx == 1 and fl_rgb and isinstance(v, str) and v.strip() and r_idx > 1:
                    if fl_rgb not in s_section_fills:
                        s_section_fills.append(fl_rgb)
                        s_sec_pairs.append((fl_rgb, fn_rgb))
                    g_sec_pairs_counts[(fl_rgb, fn_rgb)] = g_sec_pairs_counts.get((fl_rgb, fn_rgb), 0) + 1
                    if len(blocks) < 40:
                        blocks.append({
                            "row": r_idx,
                            "title": v.strip()[:80],
                            "section_fill": fl_rgb,
                            "section_font": fn_rgb,
                        })

                if r_idx == 1 and fl_rgb:
                    s_header_fills[fl_rgb] = s_header_fills.get(fl_rgb, 0) + 1
                    g_header_fills[fl_rgb] = g_header_fills.get(fl_rgb, 0) + 1
                    s_header_fonts[fn_rgb] = s_header_fonts.get(fn_rgb, 0) + 1
                    g_header_fonts[fn_rgb] = g_header_fonts.get(fn_rgb, 0) + 1

                f = cell.font
                if f and f.name:
                    s_fonts[f.name] = s_fonts.get(f.name, 0) + 1
                    g_fonts[f.name] = g_fonts.get(f.name, 0) + 1
                    if isinstance(v, str) and _ZH_CHAR_RE.search(v):
                        s_fonts_zh[f.name] = s_fonts_zh.get(f.name, 0) + 1
                        g_fonts_zh[f.name] = g_fonts_zh.get(f.name, 0) + 1
                    else:
                        s_fonts_en[f.name] = s_fonts_en.get(f.name, 0) + 1
                        g_fonts_en[f.name] = g_fonts_en.get(f.name, 0) + 1
                if f and f.size is not None:
                    sz = str(float(f.size))
                    s_sizes[sz] = s_sizes.get(sz, 0) + 1
                    g_sizes[sz] = g_sizes.get(sz, 0) + 1
                if fl_rgb:
                    s_fills.add(fl_rgb)
                    g_fills[fl_rgb] = g_fills.get(fl_rgb, 0) + 1
                nf = str(cell.number_format or "General")
                s_nfmts.add(nf)
                g_nfmts.add(nf)

                if isinstance(v, str) and v.startswith("="):
                    formula_count += 1
                    if "!" in v and fn_rgb != FORMULA_FONT:
                        g_link_colors[fn_rgb] = g_link_colors.get(fn_rgb, 0) + 1
                elif isinstance(v, (int, float)) and not isinstance(v, bool):
                    numeric_count += 1
                    if fl_rgb is None and r_idx > 1:
                        g_num_font_colors[fn_rgb] = g_num_font_colors.get(fn_rgb, 0) + 1
                    elif fl_rgb and fn_rgb == ACTUAL_FONT:
                        g_assump_fills[fl_rgb] = g_assump_fills.get(fl_rgb, 0) + 1
                        b = cell.border
                        if b and b.left and b.left.style:
                            bs = b.left.style
                            g_assump_borders[bs] = g_assump_borders.get(bs, 0) + 1

        if state != "visible":
            sheet_type = "hidden_sheet"
        elif formula_count == 0 and numeric_count == 0 and non_empty <= 2:
            sheet_type = "blank_divider"
        else:
            sheet_type = "content_sheet"

        dom_size_str = _top_mode(s_sizes, min_samples=1)
        gridlines_hidden = bool(
            ws.views and ws.views.sheetView and ws.views.sheetView[0].showGridLines is False
        )
        col_widths = {
            str(k): round(float(dim.width), 2)
            for k, dim in ws.column_dimensions.items()
            if dim.width is not None
        }
        sheet_ov: dict[str, Any] = {
            "sheet_type": sheet_type,
            "sheet_state": state,
            "non_empty_cells": non_empty,
            "formula_cells": formula_count,
            "dominant_font_size": float(dom_size_str) if dom_size_str else None,
            "dominant_font_en": _top_mode(s_fonts_en, min_samples=1),
            "dominant_font_zh": _top_mode(s_fonts_zh, min_samples=1),
            "header_fill": _top_mode(s_header_fills, min_samples=1),
            "header_font_color": _top_mode(s_header_fonts, min_samples=1),
            "fonts_observed": sorted(s_fonts.keys()),
            "fills_observed": sorted(s_fills),
            "section_fills": s_section_fills,
            "number_formats_observed": sorted(s_nfmts),
            "freeze_panes": read_freeze_panes(ws),
            "gridlines_hidden": gridlines_hidden,
            "sample_col_widths": dict(list(col_widths.items())[:15]),
            "blocks": blocks,
        }
        if s_sec_pairs:
            sheet_ov["section_styles"] = _build_section_styles_from_observed(s_sec_pairs)
        sheet_overrides[ws.title] = sheet_ov

    dom_global_size_str = _top_mode(g_sizes, min_samples=1)
    top_sec_pairs = [
        pair for pair, _ in sorted(g_sec_pairs_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    observed_sec_fills: list[str] = []
    for fl, _ in top_sec_pairs:
        if fl not in observed_sec_fills:
            observed_sec_fills.append(fl)

    defaults = default_style_profile()["workbook_defaults"]
    defaults.update({
        "dominant_font_en": _top_mode(g_fonts_en, min_samples=1) or FONT_EN,
        "dominant_font_zh": _top_mode(g_fonts_zh, min_samples=1) or FONT_ZH,
        "allowed_fonts": sorted(set(ALLOWED_DEFAULT_FONTS) | {k for k, v in g_fonts.items() if v >= 5}),
        "dominant_font_size": float(dom_global_size_str) if dom_global_size_str else float(FONT_SIZE),
        "header_fill": _top_mode(g_header_fills, min_samples=1) or HEADER_FILL,
        "header_font_color": _top_mode(g_header_fonts, min_samples=1) or HEADER_FONT,
        "actual_font_color": _top_mode(g_num_font_colors) or ACTUAL_FONT,
        "link_font_color": _top_mode(g_link_colors) or LINK_FONT,
        "assumption_style": {
            "font_color": ASSUMP_FONT,
            "fill_color": _top_mode(g_assump_fills) or ASSUMP_FILL,
            "border_style": _top_mode(g_assump_borders) or ASSUMP_BORDER,
        },
        "section_fills": observed_sec_fills or defaults["section_fills"],
        "section_styles": _build_section_styles_from_observed(top_sec_pairs),
        "number_formats": sorted(g_nfmts) or defaults["number_formats"],
    })

    return {
        "source": str(path),
        "sheet_count": len(wb.sheetnames),
        "theme_palette": {str(k): v for k, v in sorted(palette.items())},
        "workbook_defaults": defaults,
        "sheet_overrides": sheet_overrides,
    }


# ---------------------------------------------------------------------------
# 5. Mechanical Cell Styling & Adjacent Column Style Cloning
# ---------------------------------------------------------------------------


def _pick_font_name(
    value: Any,
    profile: dict[str, Any] | None = None,
    sheet_name: str | None = None,
) -> str:
    wb_def = (profile or {}).get("workbook_defaults") or {}
    sh_ov = ((profile or {}).get("sheet_overrides") or {}).get(sheet_name or "", {})
    if isinstance(value, str) and _ZH_CHAR_RE.search(value):
        return sh_ov.get("dominant_font_zh") or wb_def.get("dominant_font_zh") or FONT_ZH
    return sh_ov.get("dominant_font_en") or wb_def.get("dominant_font_en") or FONT_EN


def apply_cell_style(
    cell: Any,
    role: str,
    *,
    profile: dict[str, Any] | None = None,
    sheet_name: str | None = None,
    is_percent: bool = False,
    is_total: bool = False,
    is_link: bool = False,
    is_ratio: bool = False,
    number_format: str | None = None,
    hist_est_variant: str = "yellow",
    fill_row: bool = True,
    end_col: int | None = None,
) -> None:
    """Apply Dalton default style (or extracted workbook profile) to an openpyxl cell.

    Supported ``role`` values:
    - ``"header"``: period header row / A1 unit cell (uses profile header fill/font when given).
    - ``"historical_actual"``: reported historical actual (blue font, no fill/border).
    - ``"historical_estimate"``: historical estimate (``hist_est_variant="yellow"`` or ``"gray"``).
    - ``"driver_assumption"``: forecast driver assumptions AND direct management guidance amounts
      (blue font, pale yellow fill, hair border).
    - ``"external_input"``: static reference input without assumption fill/border (blue font).
    - ``"source_note"``: rightmost source/notes column (red font).
    - ``"target_price"``: valuation target price output (dark red bold).
    - ``"sec_report"`` / ``"sec_segment"`` / ``"sec_submodel"``: section bar headers;
      when ``fill_row=True`` (default), extends the section fill across the full row
      from column A through the sheet's last data column (or ``end_col``).
    - ``"formula"`` (or any other value such as ``"financial_output"``): same-sheet formula
      (black), cross-sheet link (``is_link=True``, green), derived ratio (``is_ratio=True``,
      italic), subtotal/total (``is_total=True``, bold).
    """
    active = profile or default_style_profile()
    wb_def = active.get("workbook_defaults") or {}
    sh_ov = (active.get("sheet_overrides") or {}).get(sheet_name or "", {})
    font_size = sh_ov.get("dominant_font_size") or wb_def.get("dominant_font_size") or FONT_SIZE
    font_name = _pick_font_name(cell.value, active, sheet_name)

    assump_cfg = wb_def.get("assumption_style") or {}
    assump_font_col = assump_cfg.get("font_color") or ASSUMP_FONT
    assump_fill_col = assump_cfg.get("fill_color") or ASSUMP_FILL
    assump_border = assump_cfg.get("border_style") or ASSUMP_BORDER

    if role == "header":
        hdr_fill = sh_ov.get("header_fill") or wb_def.get("header_fill") or HEADER_FILL
        hdr_font = sh_ov.get("header_font_color") or wb_def.get("header_font_color") or HEADER_FONT
        cell.font = Font(name=font_name, size=font_size, bold=True, color=hdr_font)
        cell.fill = PatternFill(fill_type="solid", fgColor=hdr_fill)
        cell.border = Border()
        cell.alignment = Alignment(horizontal="left" if cell.column == 1 else "right")
    elif role == "historical_actual":
        col = wb_def.get("actual_font_color") or ACTUAL_FONT
        cell.font = Font(name=font_name, size=font_size, bold=is_total, italic=is_ratio, color=col)
        cell.fill = PatternFill(fill_type=None)
        cell.border = Border()
    elif role == "historical_estimate":
        fill_hex = HIST_EST_FILL_GRAY if hist_est_variant == "gray" else HIST_EST_FILL_YELLOW
        cell.font = Font(
            name=font_name,
            size=font_size,
            bold=is_total,
            italic=is_percent or is_ratio,
            color=HIST_EST_FONT,
        )
        cell.fill = PatternFill(fill_type="solid", fgColor=fill_hex)
        if hist_est_variant == "yellow":
            side = Side(style=assump_border, color="000000")
            cell.border = Border(left=side, right=side, top=side, bottom=side)
        else:
            cell.border = Border()
    elif role == "driver_assumption":
        cell.font = Font(
            name=font_name,
            size=font_size,
            bold=is_total,
            italic=is_percent or is_ratio,
            color=assump_font_col,
        )
        cell.fill = PatternFill(fill_type="solid", fgColor=assump_fill_col)
        side = Side(style=assump_border, color="000000")
        cell.border = Border(left=side, right=side, top=side, bottom=side)
    elif role == "external_input":
        col = wb_def.get("actual_font_color") or ACTUAL_FONT
        cell.font = Font(name=font_name, size=font_size, bold=is_total, italic=is_percent, color=col)
        cell.fill = PatternFill(fill_type=None)
        cell.border = Border()
    elif role == "source_note":
        col = wb_def.get("source_note_font_color") or SOURCE_NOTE_FONT
        cell.font = Font(name=font_name, size=font_size, color=col)
        cell.fill = PatternFill(fill_type=None)
        cell.border = Border()
    elif role == "target_price":
        col = wb_def.get("target_price_font_color") or TARGET_PRICE_FONT
        cell.font = Font(name=font_name, size=font_size, bold=True, color=col)
        cell.fill = PatternFill(fill_type=None)
        cell.border = Border()
    elif role in ("sec_report", "sec_segment", "sec_submodel"):
        # section_styles only maps known default colors; for existing sheets with custom
        # section fills, locate reference rows via profile's blocks and copy cell styles.
        sh_sec = (sh_ov.get("section_styles") or {}).get(role)
        wb_sec = (wb_def.get("section_styles") or {}).get(role)
        default_sec = _default_section_styles()[role]
        sec_cfg = sh_sec or wb_sec or default_sec
        sec_fill_hex = sec_cfg.get("fill_color") or default_sec["fill_color"]
        sec_font_hex = sec_cfg.get("font_color") or default_sec["font_color"]
        cell.font = Font(
            name=font_name,
            size=font_size,
            bold=True,
            color=sec_font_hex,
        )
        cell.fill = PatternFill(
            fill_type="solid",
            fgColor=sec_fill_hex,
        )
        cell.border = Border()
        ws_parent = getattr(cell, "parent", None)
        if fill_row and ws_parent is not None:
            last_col = (
                int(end_col)
                if end_col is not None
                else max(int(cell.column), find_section_end_col(ws_parent, row=int(cell.row)))
            )
            fill_section_row(ws_parent, int(cell.row), fill_color=sec_fill_hex, end_col=last_col, skip_col=int(cell.column))
    else:
        color = (wb_def.get("link_font_color") or LINK_FONT) if is_link else (
            wb_def.get("formula_font_color") or FORMULA_FONT
        )
        cell.font = Font(name=font_name, size=font_size, bold=is_total, italic=is_ratio, color=color)
        cell.fill = PatternFill(fill_type=None)
        cell.border = Border()

    if number_format is not None:
        cell.number_format = number_format
    elif is_percent or is_ratio:
        cell.number_format = FMT_PCT


def _collect_col_style_dims(ws: Any) -> list[tuple[int, int, Any]]:
    """Collect ``(c_min, c_max, col_dim)`` for column dimensions that carry an explicit style."""
    out: list[tuple[int, int, Any]] = []
    for key, dim in (getattr(ws, "column_dimensions", None) or {}).items():
        if not getattr(dim, "has_style", False):
            continue
        c_min = getattr(dim, "min", None)
        c_max = getattr(dim, "max", None)
        if c_min is not None and c_max is not None:
            lo, hi = int(c_min), int(c_max)
            out.append((lo, max(lo, hi), dim))
        elif isinstance(key, str) and key.isalpha():
            ci = column_index_from_string(key.upper())
            out.append((ci, ci, dim))
    return out


def _lookup_col_style_dim(col_dims: list[tuple[int, int, Any]], c_idx: int) -> Any | None:
    for c_min, c_max, dim in reversed(col_dims):
        if c_min <= c_idx <= c_max:
            return dim
    return None


def fill_section_row(
    ws: Any,
    row: int,
    *,
    fill_color: str | None = None,
    src_cell: Any | None = None,
    end_col: int | None = None,
    skip_col: int | None = None,
) -> int:
    """Extend a solid section-header fill across columns ``A..end_col`` on ``row``.

    Pass either ``fill_color`` (6-hex RGB) or ``src_cell`` (whose ``fill`` is copied
    verbatim, preserving theme+tint fills). Skips every merged-range interior cell
    (same-row and cross-row) without creating or altering it, preserves existing cell
    values/formulas/non-fill styles, inherits column style (falling back to row style)
    on newly created/unstyled cells before applying only fill, and returns ``last_col``.
    """
    last_col = int(end_col) if end_col is not None else max(1, find_section_end_col(ws, row=row))
    if src_cell is not None:
        base_fill = copy.copy(src_cell.fill)
    elif fill_color:
        base_fill = PatternFill(fill_type="solid", fgColor=str(fill_color).strip().upper())
    else:
        a_cell = _get_stored_cell(ws, row, 1)
        base_fill = copy.copy(a_cell.fill) if a_cell is not None else PatternFill(fill_type=None)
    if not getattr(base_fill, "fill_type", None) or base_fill.fill_type == "none":
        return last_col

    merge_masters = _build_merge_master_map(ws)
    col_dims = _collect_col_style_dims(ws)
    raw_row_dim = (getattr(ws, "row_dimensions", None) or {}).get(row)
    row_dim = raw_row_dim if (raw_row_dim is not None and getattr(raw_row_dim, "has_style", False)) else None

    for c_idx in range(1, last_col + 1):
        if skip_col is not None and c_idx == skip_col:
            continue
        if (row, c_idx) in merge_masters:
            continue
        existed = _get_stored_cell(ws, row, c_idx) is not None
        target = ws.cell(row, c_idx)
        if isinstance(target, MergedCell):
            continue
        if not existed or not getattr(target, "has_style", False):
            base_dim = _lookup_col_style_dim(col_dims, c_idx)
            if base_dim is None:
                base_dim = row_dim
            if base_dim is not None:
                target.font = copy.copy(base_dim.font)
                target.border = copy.copy(base_dim.border)
                target.alignment = copy.copy(base_dim.alignment)
                target.protection = copy.copy(base_dim.protection)
                target.number_format = base_dim.number_format
        target.fill = copy.copy(base_fill)
    return last_col


def apply_section_row_style(
    ws: Any,
    row: int,
    role: str = "sec_report",
    *,
    profile: dict[str, Any] | None = None,
    sheet_name: str | None = None,
    end_col: int | None = None,
    fill_color: str | None = None,
    font_color: str | None = None,
) -> int:
    """Style a section header row across ``A..end_col`` with one uniform fill.

    Styles cell ``A{row}`` with bold font and section fill (from ``fill_color`` /
    ``font_color`` if given, otherwise from ``profile`` or ``role`` defaults) and
    extends the same solid fill across columns ``A..end_col`` (default: ``find_section_end_col``).
    Returns ``last_col``.
    """
    last_col = int(end_col) if end_col is not None else max(1, find_section_end_col(ws, row=row))
    a_cell = ws.cell(row, 1)
    if fill_color is not None:
        active = profile or default_style_profile()
        wb_def = active.get("workbook_defaults") or {}
        sh_ov = (active.get("sheet_overrides") or {}).get(sheet_name or ws.title or "", {})
        font_size = sh_ov.get("dominant_font_size") or wb_def.get("dominant_font_size") or FONT_SIZE
        font_name = _pick_font_name(a_cell.value, active, sheet_name or ws.title)
        a_cell.font = Font(
            name=font_name,
            size=font_size,
            bold=True,
            color=(font_color or FORMULA_FONT).strip().upper(),
        )
        a_cell.fill = PatternFill(fill_type="solid", fgColor=fill_color.strip().upper())
        a_cell.border = Border()
        fill_section_row(ws, row, fill_color=fill_color, end_col=last_col, skip_col=1)
        return last_col

    sec_role = role if role in ("sec_report", "sec_segment", "sec_submodel") else "sec_report"
    apply_cell_style(
        a_cell,
        sec_role,
        profile=profile,
        sheet_name=sheet_name or ws.title,
        fill_row=True,
        end_col=last_col,
    )
    return last_col


def _build_merge_master_map(ws: Any) -> dict[tuple[int, int], tuple[int, int]]:
    """Map every covered cell ``(r, c)`` in merged ranges to its master ``(top, left)``."""
    out: dict[tuple[int, int], tuple[int, int]] = {}
    merged = getattr(ws, "merged_cells", None)
    ranges = getattr(merged, "ranges", None) if merged is not None else None
    if not ranges:
        return out
    for rng in ranges:
        min_c, min_r, max_c, max_r = rng.bounds
        for r in range(min_r, max_r + 1):
            for c in range(min_c, max_c + 1):
                if r != min_r or c != min_c:
                    out[(r, c)] = (min_r, min_c)
    return out


def _evaluate_section_header_row(
    row_idx: int,
    row_cells: dict[int, Any],
    end_col: int,
    palette: dict[int, str] | None,
    *,
    header_row: int,
) -> tuple[str, str] | None:
    """Return ``(title, fill_rgb)`` if ``row_idx`` qualifies as a colored section header row."""
    if row_idx <= max(1, int(header_row or 1)):
        return None
    a_cell = row_cells.get(1)
    if a_cell is None:
        return None
    a_val = a_cell.value
    if not isinstance(a_val, str):
        return None
    title = a_val.strip()
    if not title or title.startswith("="):
        return None
    fl_rgb = get_cell_fill_rgb(a_cell, palette)
    if not fl_rgb or fl_rgb == "FFFFFF":
        return None

    other_text_cols = 0
    for c_idx, cell in row_cells.items():
        if c_idx == 1 or c_idx > end_col:
            continue
        v = cell.value
        if v is None or (isinstance(v, str) and not v.strip()):
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return None
        if isinstance(v, str) and v.strip().startswith("="):
            return None
        other_text_cols += 1
    if other_text_cols > 1:
        return None
    return (title[:80], fl_rgb)


def is_section_header_row(
    ws: Any,
    row_idx: int,
    palette: dict[int, str] | None = None,
    *,
    header_row: int | None = None,
    end_col: int | None = None,
) -> bool:
    """Return True iff ``row_idx`` on ``ws`` has the colored section-header row role (sparse-safe)."""
    resolved_end = int(end_col) if end_col is not None else find_section_end_col(ws, row=row_idx)
    if resolved_end < 1:
        return False
    row_cells: dict[int, Any] = {}
    for r_i, c_i, cell in _iter_stored_cells(ws):
        if r_i == row_idx and 1 <= c_i <= resolved_end:
            row_cells[c_i] = cell
    return _evaluate_section_header_row(
        row_idx,
        row_cells,
        resolved_end,
        palette,
        header_row=header_row or 1,
    ) is not None


def detect_section_header_rows(
    ws: Any,
    palette: dict[int, str] | None = None,
    *,
    header_row: int | None = None,
    last_data_col: int | None = None,
    structure: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Detect colored section header rows and report their horizontal fill coverage.

    Sparse-safe (reads only stored cells). Unified merge rule:
    - A same-row merged range counts once at its master cell on ``r_idx``.
    - Interior cells of a cross-row merge (master on another row) are excluded from
      fillable slots so coverage matches what ``fill_section_row`` / ``fix-view`` write.
    """
    struct = structure if structure is not None else _detect_sheet_period_structure(ws)
    hdr_r = max(1, int(header_row if header_row is not None else (struct.get("header_row") or 1)))
    by_row = _group_stored_cells_by_row(ws)
    merge_masters = _build_merge_master_map(ws)
    results: list[dict[str, Any]] = []

    for r_idx in sorted(by_row.keys()):
        if r_idx <= hdr_r:
            continue
        row_end = (
            int(last_data_col)
            if last_data_col is not None
            else find_section_end_col(ws, row=r_idx, structure=struct)
        )
        if row_end < 1:
            continue
        row_cells = by_row[r_idx]
        evaluated = _evaluate_section_header_row(r_idx, row_cells, row_end, palette, header_row=hdr_r)
        if evaluated is None:
            continue
        title, fl_rgb = evaluated

        filled_slots = 0
        expected_slots = 0
        missing_cols: list[int] = []
        for c_idx in range(1, row_end + 1):
            if (r_idx, c_idx) in merge_masters:
                # Same-row merge interior is already represented once by its master on r_idx;
                # cross-row merge interior belongs to another row's master and is not fillable here.
                continue
            expected_slots += 1
            cell = row_cells.get(c_idx)
            c_fill = get_cell_fill_rgb(cell, palette) if cell is not None else None
            if c_fill == fl_rgb:
                filled_slots += 1
            else:
                missing_cols.append(c_idx)

        results.append({
            "row": r_idx,
            "title": title,
            "fill_rgb": fl_rgb,
            "filled_cols": filled_slots,
            "expected_cols": expected_slots,
            "last_data_col": row_end,
            "is_full": len(missing_cols) == 0,
            "missing_cols_count": len(missing_cols),
        })
    return results


def clone_period_column_style(
    ws: Any,
    src_col: int | str,
    dst_col: int | str,
    *,
    max_row: int | None = None,
    copy_width: bool = True,
    copy_outline: bool = False,
) -> None:
    """Clone full cell styles (including protection) and column width from a period column.

    Skips destination cells that are non-top-left ``MergedCell`` instances.
    """
    src_idx = column_index_from_string(src_col) if isinstance(src_col, str) else src_col
    dst_idx = column_index_from_string(dst_col) if isinstance(dst_col, str) else dst_col
    src_ltr = get_column_letter(src_idx)
    dst_ltr = get_column_letter(dst_idx)

    end_row = max_row if max_row is not None else (ws.max_row or 1)
    for r in range(1, end_row + 1):
        sc = ws.cell(r, src_idx)
        dc = ws.cell(r, dst_idx)
        if isinstance(dc, MergedCell):
            continue
        if sc.has_style:
            dc.font = copy.copy(sc.font)
            dc.fill = copy.copy(sc.fill)
            dc.border = copy.copy(sc.border)
            dc.alignment = copy.copy(sc.alignment)
            dc.protection = copy.copy(sc.protection)
            dc.number_format = sc.number_format

    if copy_width:
        sdim = ws.column_dimensions.get(src_ltr)
        if sdim is None or sdim.width is None:
            for cd in ws.column_dimensions.values():
                if (
                    cd.min is not None
                    and cd.max is not None
                    and cd.min <= src_idx <= cd.max
                    and cd.width is not None
                ):
                    sdim = cd
                    break
        if sdim is not None and sdim.width is not None:
            ddim = ws.column_dimensions[dst_ltr]
            ddim.width = sdim.width
            if copy_outline:
                ddim.outlineLevel = sdim.outlineLevel
                ddim.hidden = sdim.hidden


# ---------------------------------------------------------------------------
# 6. Read-Only OOXML Parts Diff (`parts-diff`)
# ---------------------------------------------------------------------------


def _resolve_rel_target(base_part: str, target: str) -> str:
    """Resolve a relative OOXML relationship Target against ``base_part``."""
    t = target.replace("\\", "/")
    if t.startswith("/"):
        return posixpath.normpath(t.lstrip("/"))
    base_dir = posixpath.dirname(base_part)
    return posixpath.normpath(posixpath.join(base_dir, t))


def _rels_path_for(part: str) -> str:
    d = posixpath.dirname(part)
    b = posixpath.basename(part)
    return f"{d}/_rels/{b}.rels" if d else f"_rels/{b}.rels"


def _read_rels(zf: zipfile.ZipFile, part: str, name_set: set[str]) -> dict[str, tuple[str, str]]:
    """Return ``{rId: (rel_type, resolved_target)}`` for ``part``."""
    rp = _rels_path_for(part)
    if rp not in name_set:
        return {}
    out: dict[str, tuple[str, str]] = {}
    try:
        root = etree.fromstring(zf.read(rp), _XML_PARSER)
    except Exception:
        return out
    for rel in root.iter(f"{{{_PKG_REL_NS}}}Relationship"):
        rid = rel.get("Id") or ""
        rtype = rel.get("Type") or ""
        target = rel.get("Target") or ""
        if not rid or not target:
            continue
        if (rel.get("TargetMode") or "").lower() == "external":
            continue
        out[rid] = (rtype, _resolve_rel_target(part, target))
    return out


def _inspect_workbook_parts(xlsx_path: Path) -> dict[str, Any]:
    """Read-only zip/XML inventory of OOXML parts and per-sheet attachments."""
    with zipfile.ZipFile(xlsx_path, "r") as zf:
        names = sorted(zf.namelist())
        name_set = set(names)

        media = [
            n for n in names
            if n.startswith("xl/media/") and not n.endswith("/") and "/_rels/" not in n
        ]
        media_by_ext: dict[str, int] = defaultdict(int)
        for m in media:
            ext = Path(m).suffix.lower().lstrip(".") or "unknown"
            media_by_ext[ext] += 1

        drawings = [
            n for n in names
            if n.startswith("xl/drawings/") and not n.endswith("/") and "/_rels/" not in n
        ]
        charts = [
            n for n in names
            if n.startswith("xl/charts/") and n.endswith(".xml") and "/_rels/" not in n
        ]
        ext_links = [
            n for n in names
            if n.startswith("xl/externalLinks/") and n.endswith(".xml") and "/_rels/" not in n
        ]
        pivots = [
            n for n in names
            if n.startswith("xl/pivotTables/") and n.endswith(".xml") and "/_rels/" not in n
        ]
        slicers = [
            n for n in names
            if n.startswith("xl/slicers/") and n.endswith(".xml") and "/_rels/" not in n
        ]
        threaded_comments = [
            n for n in names
            if n.startswith("xl/threadedComments/") and n.endswith(".xml") and "/_rels/" not in n
        ]
        has_vba = "xl/vbaProject.bin" in name_set
        vba_parts = ["xl/vbaProject.bin"] if has_vba else []

        # Map worksheet XML parts to worksheet titles via workbook.xml + rels
        wb_rels = _read_rels(zf, "xl/workbook.xml", name_set)
        sheet_order: list[str] = []
        sheet_info: dict[str, dict[str, Any]] = {}

        if "xl/workbook.xml" in name_set:
            try:
                wb_root = etree.fromstring(zf.read("xl/workbook.xml"), _XML_PARSER)
            except Exception:
                wb_root = None
            if wb_root is not None:
                for sh_el in wb_root.iter(f"{{{_SML_NS}}}sheet"):
                    title = sh_el.get("name") or ""
                    rid = sh_el.get(f"{{{_REL_DOC_NS}}}id") or ""
                    if not title or rid not in wb_rels:
                        continue
                    sh_part = wb_rels[rid][1]
                    if sh_part not in name_set:
                        continue
                    sheet_order.append(title)

                    # Trace drawings, media, charts, pivots attached to this sheet
                    sh_rels = _read_rels(zf, sh_part, name_set)
                    sh_drawings: set[str] = set()
                    sh_charts: set[str] = set()
                    sh_media: set[str] = set()
                    sh_pivots: set[str] = set()
                    for _, tgt in sh_rels.values():
                        if tgt.startswith("xl/drawings/") and "/_rels/" not in tgt:
                            sh_drawings.add(tgt)
                            for _, dtgt in _read_rels(zf, tgt, name_set).values():
                                if dtgt.startswith("xl/media/") and "/_rels/" not in dtgt:
                                    sh_media.add(dtgt)
                                elif (
                                    dtgt.startswith("xl/charts/")
                                    and dtgt.endswith(".xml")
                                    and "/_rels/" not in dtgt
                                ):
                                    sh_charts.add(dtgt)
                        elif tgt.startswith("xl/charts/") and tgt.endswith(".xml") and "/_rels/" not in tgt:
                            sh_charts.add(tgt)
                        elif tgt.startswith("xl/pivotTables/") and tgt.endswith(".xml") and "/_rels/" not in tgt:
                            sh_pivots.add(tgt)

                    sh_media_by_ext: dict[str, int] = defaultdict(int)
                    for m in sh_media:
                        ext = Path(m).suffix.lower().lstrip(".") or "unknown"
                        sh_media_by_ext[ext] += 1

                    # Inspect worksheet XML for <extLst>, x14 conditional formatting, data validations, sparklines
                    has_extlst = False
                    ext_uris: list[str] = []
                    x14_cf_count = 0
                    dv_count = 0
                    sparkline_count = 0
                    try:
                        sh_root = etree.fromstring(zf.read(sh_part), _XML_PARSER)
                        for el in sh_root.iter():
                            tag = el.tag if isinstance(el.tag, str) else ""
                            if tag.endswith("}extLst") or tag == "extLst":
                                has_extlst = True
                            elif tag.endswith("}ext") or tag == "ext":
                                uri = el.get("uri")
                                if uri and uri not in ext_uris:
                                    ext_uris.append(uri)
                            elif tag == f"{{{_X14_NS}}}conditionalFormatting":
                                x14_cf_count += 1
                            elif tag in (f"{{{_SML_NS}}}dataValidation", f"{{{_X14_NS}}}dataValidation"):
                                dv_count += 1
                            elif tag == f"{{{_X14_NS}}}sparklineGroup":
                                sparkline_count += 1
                    except Exception:
                        pass

                    sheet_info[title] = {
                        "part": sh_part,
                        "media": sorted(sh_media),
                        "media_count": len(sh_media),
                        "media_by_ext": dict(sorted(sh_media_by_ext.items())),
                        "drawings": sorted(sh_drawings),
                        "drawings_count": len(sh_drawings),
                        "charts": sorted(sh_charts),
                        "charts_count": len(sh_charts),
                        "pivots": sorted(sh_pivots),
                        "pivots_count": len(sh_pivots),
                        "has_extlst": has_extlst,
                        "ext_uris": sorted(ext_uris),
                        "x14_cf_count": x14_cf_count,
                        "data_validations_count": dv_count,
                        "sparklines_count": sparkline_count,
                    }

    return {
        "package_parts": {
            "media": media,
            "drawings": drawings,
            "charts": charts,
            "external_links": ext_links,
            "pivot_tables": pivots,
            "slicers": slicers,
            "threaded_comments": threaded_comments,
            "vba_project": vba_parts,
        },
        "package_counts": {
            "media": len(media),
            "media_by_ext": dict(sorted(media_by_ext.items())),
            "drawings": len(drawings),
            "charts": len(charts),
            "external_links": len(ext_links),
            "pivot_tables": len(pivots),
            "slicers": len(slicers),
            "threaded_comments": len(threaded_comments),
            "vba_project": 1 if has_vba else 0,
            "sheets_with_extlst": sum(1 for v in sheet_info.values() if v["has_extlst"]),
            "sheets_with_x14_cf": sum(1 for v in sheet_info.values() if v["x14_cf_count"] > 0),
            "x14_cf_total": sum(v["x14_cf_count"] for v in sheet_info.values()),
            "data_validations_total": sum(v["data_validations_count"] for v in sheet_info.values()),
            "sparklines_total": sum(v["sparklines_count"] for v in sheet_info.values()),
        },
        "sheet_order": sheet_order,
        "sheets": sheet_info,
    }


def _count_media_by_ext(media_paths: list[str]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for m in media_paths:
        ext = Path(m).suffix.lower().lstrip(".") or "unknown"
        counts[ext] += 1
    return dict(sorted(counts.items()))


def diff_workbook_parts(orig_path: str | Path, new_path: str | Path) -> dict[str, Any]:
    """Compare OOXML part paths and per-sheet XML rule counts between two workbooks.

    Read-only advisory tool: compares package/sheet part paths (media, drawings,
    charts, externalLinks, pivot tables, slicers, comments, VBA) and per-sheet
    rule counts (``<extLst>``, x14 conditional formatting, data validations,
    sparklines) separately without cancelling additions against removals.
    Equal-count rule replacements on the same sheet and content changes inside an
    unchanged part path are outside the scope of this comparison.
    """
    p_orig = Path(orig_path)
    p_new = Path(new_path)
    if not p_orig.is_file():
        return {"status": "error", "message": f"Original file not found: {p_orig}"}
    if not p_new.is_file():
        return {"status": "error", "message": f"New file not found: {p_new}"}

    try:
        inv_orig = _inspect_workbook_parts(p_orig)
    except Exception as exc:
        return {"status": "error", "message": f"Failed to read original workbook zip: {exc}"}
    try:
        inv_new = _inspect_workbook_parts(p_new)
    except Exception as exc:
        return {"status": "error", "message": f"Failed to read new workbook zip: {exc}"}

    oc = inv_orig["package_counts"]
    nc = inv_new["package_counts"]
    op = inv_orig["package_parts"]
    np_parts = inv_new["package_parts"]

    # Package-level path-based removals and additions (never cancel additions against removals)
    pkg_losses: dict[str, int] = {}
    pkg_additions: dict[str, int] = {}
    pkg_parts_removed: dict[str, list[str]] = {}
    pkg_parts_added: dict[str, list[str]] = {}
    for key in (
        "media",
        "drawings",
        "charts",
        "external_links",
        "pivot_tables",
        "slicers",
        "threaded_comments",
        "vba_project",
    ):
        orig_set = set(op.get(key) or ())
        new_set = set(np_parts.get(key) or ())
        removed = sorted(orig_set - new_set)
        added = sorted(new_set - orig_set)
        if removed:
            pkg_losses[key] = len(removed)
            pkg_parts_removed[key] = removed
        if added:
            pkg_additions[key] = len(added)
            pkg_parts_added[key] = added

    media_ext_losses = _count_media_by_ext(pkg_parts_removed.get("media", []))
    media_ext_additions = _count_media_by_ext(pkg_parts_added.get("media", []))

    orig_sheets = inv_orig["sheets"]
    new_sheets = inv_new["sheets"]
    sheets_removed = [s for s in inv_orig["sheet_order"] if s not in new_sheets]
    sheets_added = [s for s in inv_new["sheet_order"] if s not in orig_sheets]

    # Sheet-XML-derived counts aggregated per sheet (additions on one sheet never cancel removals on another)
    all_sheet_titles: list[str] = list(inv_orig["sheet_order"])
    for title in inv_new["sheet_order"]:
        if title not in orig_sheets:
            all_sheet_titles.append(title)

    sheets_with_extlst_lost = 0
    sheets_with_extlst_added = 0
    sheets_with_x14_cf_lost = 0
    sheets_with_x14_cf_added = 0
    x14_cf_lost_total = 0
    x14_cf_added_total = 0
    dv_lost_total = 0
    dv_added_total = 0
    sparklines_lost_total = 0
    sparklines_added_total = 0

    for title in all_sheet_titles:
        os_i = orig_sheets.get(title)
        ns_i = new_sheets.get(title)

        o_extlst = bool(os_i["has_extlst"]) if os_i else False
        n_extlst = bool(ns_i["has_extlst"]) if ns_i else False
        if o_extlst and not n_extlst:
            sheets_with_extlst_lost += 1
        elif n_extlst and not o_extlst:
            sheets_with_extlst_added += 1

        o_x14 = int(os_i["x14_cf_count"]) if os_i else 0
        n_x14 = int(ns_i["x14_cf_count"]) if ns_i else 0
        if o_x14 > 0 and n_x14 == 0:
            sheets_with_x14_cf_lost += 1
        elif n_x14 > 0 and o_x14 == 0:
            sheets_with_x14_cf_added += 1
        if o_x14 > n_x14:
            x14_cf_lost_total += o_x14 - n_x14
        elif n_x14 > o_x14:
            x14_cf_added_total += n_x14 - o_x14

        o_dv = int(os_i["data_validations_count"]) if os_i else 0
        n_dv = int(ns_i["data_validations_count"]) if ns_i else 0
        if o_dv > n_dv:
            dv_lost_total += o_dv - n_dv
        elif n_dv > o_dv:
            dv_added_total += n_dv - o_dv

        o_sp = int(os_i["sparklines_count"]) if os_i else 0
        n_sp = int(ns_i["sparklines_count"]) if ns_i else 0
        if o_sp > n_sp:
            sparklines_lost_total += o_sp - n_sp
        elif n_sp > o_sp:
            sparklines_added_total += n_sp - o_sp

    for key, lost_val, added_val in (
        ("sheets_with_extlst", sheets_with_extlst_lost, sheets_with_extlst_added),
        ("sheets_with_x14_cf", sheets_with_x14_cf_lost, sheets_with_x14_cf_added),
        ("x14_cf_total", x14_cf_lost_total, x14_cf_added_total),
        ("data_validations_total", dv_lost_total, dv_added_total),
        ("sparklines_total", sparklines_lost_total, sparklines_added_total),
    ):
        if lost_val > 0:
            pkg_losses[key] = lost_val
        if added_val > 0:
            pkg_additions[key] = added_val

    sheet_losses: list[dict[str, Any]] = []
    sheet_additions: list[dict[str, Any]] = []
    affected_by_type: dict[str, list[str]] = defaultdict(list)
    added_sheets_by_type: dict[str, list[str]] = defaultdict(list)

    removed_media_set = set(pkg_parts_removed.get("media", ()))
    removed_drawings_set = set(pkg_parts_removed.get("drawings", ()))
    removed_charts_set = set(pkg_parts_removed.get("charts", ()))
    removed_pivots_set = set(pkg_parts_removed.get("pivot_tables", ()))
    added_media_set = set(pkg_parts_added.get("media", ()))
    added_drawings_set = set(pkg_parts_added.get("drawings", ()))
    added_charts_set = set(pkg_parts_added.get("charts", ()))
    added_pivots_set = set(pkg_parts_added.get("pivot_tables", ()))

    for title in inv_orig["sheet_order"]:
        os_i = orig_sheets[title]
        if title not in new_sheets:
            if set(os_i["media"]) & removed_media_set:
                affected_by_type["media"].append(title)
            if set(os_i["drawings"]) & removed_drawings_set:
                affected_by_type["drawings"].append(title)
            if set(os_i["charts"]) & removed_charts_set:
                affected_by_type["charts"].append(title)
            if set(os_i["pivots"]) & removed_pivots_set:
                affected_by_type["pivot_tables"].append(title)
            if os_i["has_extlst"]:
                affected_by_type["extlst"].append(title)
            if os_i["x14_cf_count"] > 0:
                affected_by_type["x14_conditional_formatting"].append(title)
            if os_i["data_validations_count"] > 0:
                affected_by_type["data_validations"].append(title)
            if os_i["sparklines_count"] > 0:
                affected_by_type["sparklines"].append(title)
            continue

        ns_i = new_sheets[title]
        loss: dict[str, Any] = {}
        gain: dict[str, Any] = {}

        sh_media_removed = sorted(set(os_i["media"]) - set(ns_i["media"]))
        sh_media_added = sorted(set(ns_i["media"]) - set(os_i["media"]))
        if sh_media_removed:
            ext_d = _count_media_by_ext(sh_media_removed)
            loss["media_lost"] = len(sh_media_removed)
            loss["media_removed"] = sh_media_removed
            if ext_d:
                loss["media_ext_lost"] = ext_d
            affected_by_type["media"].append(title)
        if sh_media_added:
            ext_a = _count_media_by_ext(sh_media_added)
            gain["media_added"] = len(sh_media_added)
            gain["media_added_parts"] = sh_media_added
            if ext_a:
                gain["media_ext_added"] = ext_a
            added_sheets_by_type["media"].append(title)

        sh_drawings_removed = sorted(set(os_i["drawings"]) - set(ns_i["drawings"]))
        sh_drawings_added = sorted(set(ns_i["drawings"]) - set(os_i["drawings"]))
        if sh_drawings_removed:
            loss["drawings_lost"] = len(sh_drawings_removed)
            loss["drawings_removed"] = sh_drawings_removed
            affected_by_type["drawings"].append(title)
        if sh_drawings_added:
            gain["drawings_added"] = len(sh_drawings_added)
            gain["drawings_added_parts"] = sh_drawings_added
            added_sheets_by_type["drawings"].append(title)

        sh_charts_removed = sorted(set(os_i["charts"]) - set(ns_i["charts"]))
        sh_charts_added = sorted(set(ns_i["charts"]) - set(os_i["charts"]))
        if sh_charts_removed:
            loss["charts_lost"] = len(sh_charts_removed)
            loss["charts_removed"] = sh_charts_removed
            affected_by_type["charts"].append(title)
        if sh_charts_added:
            gain["charts_added"] = len(sh_charts_added)
            gain["charts_added_parts"] = sh_charts_added
            added_sheets_by_type["charts"].append(title)

        sh_pivots_removed = sorted(set(os_i["pivots"]) - set(ns_i["pivots"]))
        sh_pivots_added = sorted(set(ns_i["pivots"]) - set(os_i["pivots"]))
        if sh_pivots_removed:
            loss["pivots_lost"] = len(sh_pivots_removed)
            loss["pivots_removed"] = sh_pivots_removed
            affected_by_type["pivot_tables"].append(title)
        if sh_pivots_added:
            gain["pivots_added"] = len(sh_pivots_added)
            gain["pivots_added_parts"] = sh_pivots_added
            added_sheets_by_type["pivot_tables"].append(title)

        ext_uris_lost = sorted(set(os_i["ext_uris"]) - set(ns_i["ext_uris"]))
        ext_uris_added = sorted(set(ns_i["ext_uris"]) - set(os_i["ext_uris"]))
        if os_i["has_extlst"] and not ns_i["has_extlst"]:
            loss["extlst_lost"] = True
            affected_by_type["extlst"].append(title)
        elif ext_uris_lost:
            loss["ext_uris_lost"] = ext_uris_lost
            affected_by_type["extlst"].append(title)

        if ns_i["has_extlst"] and not os_i["has_extlst"]:
            gain["extlst_added"] = True
            added_sheets_by_type["extlst"].append(title)
        elif ext_uris_added:
            gain["ext_uris_added"] = ext_uris_added
            added_sheets_by_type["extlst"].append(title)

        if os_i["x14_cf_count"] > ns_i["x14_cf_count"]:
            loss["x14_cf_lost"] = os_i["x14_cf_count"] - ns_i["x14_cf_count"]
            affected_by_type["x14_conditional_formatting"].append(title)
        elif ns_i["x14_cf_count"] > os_i["x14_cf_count"]:
            gain["x14_cf_added"] = ns_i["x14_cf_count"] - os_i["x14_cf_count"]
            added_sheets_by_type["x14_conditional_formatting"].append(title)

        if os_i["data_validations_count"] > ns_i["data_validations_count"]:
            loss["data_validations_lost"] = os_i["data_validations_count"] - ns_i["data_validations_count"]
            affected_by_type["data_validations"].append(title)
        elif ns_i["data_validations_count"] > os_i["data_validations_count"]:
            gain["data_validations_added"] = ns_i["data_validations_count"] - os_i["data_validations_count"]
            added_sheets_by_type["data_validations"].append(title)

        if os_i["sparklines_count"] > ns_i["sparklines_count"]:
            loss["sparklines_lost"] = os_i["sparklines_count"] - ns_i["sparklines_count"]
            affected_by_type["sparklines"].append(title)
        elif ns_i["sparklines_count"] > os_i["sparklines_count"]:
            gain["sparklines_added"] = ns_i["sparklines_count"] - os_i["sparklines_count"]
            added_sheets_by_type["sparklines"].append(title)

        if loss:
            sheet_losses.append({"sheet": title, **loss})
        if gain:
            sheet_additions.append({"sheet": title, **gain})

    for title in sheets_added:
        ns_i = new_sheets[title]
        if set(ns_i["media"]) & added_media_set:
            added_sheets_by_type["media"].append(title)
        if set(ns_i["drawings"]) & added_drawings_set:
            added_sheets_by_type["drawings"].append(title)
        if set(ns_i["charts"]) & added_charts_set:
            added_sheets_by_type["charts"].append(title)
        if set(ns_i["pivots"]) & added_pivots_set:
            added_sheets_by_type["pivot_tables"].append(title)
        if ns_i["has_extlst"]:
            added_sheets_by_type["extlst"].append(title)
        if ns_i["x14_cf_count"] > 0:
            added_sheets_by_type["x14_conditional_formatting"].append(title)
        if ns_i["data_validations_count"] > 0:
            added_sheets_by_type["data_validations"].append(title)
        if ns_i["sparklines_count"] > 0:
            added_sheets_by_type["sparklines"].append(title)

    def _fmt_sheets(sh_list: list[str]) -> str:
        if not sh_list:
            return ""
        shown = "、".join(sh_list[:8])
        suffix = f" 等共 {len(sh_list)} 张表" if len(sh_list) > 8 else f"（共 {len(sh_list)} 张表）"
        return f"涉及 {shown}{suffix}"

    def _fmt_parts(parts: list[str], limit: int = 5) -> str:
        if not parts:
            return ""
        shown = "、".join(parts[:limit])
        return f"{shown} 等共 {len(parts)} 个" if len(parts) > limit else shown

    summary_clauses: list[str] = []
    media_lost_cnt = pkg_losses.get("media") or sum(s.get("media_lost", 0) for s in sheet_losses)
    if media_lost_cnt > 0:
        removed_media = pkg_parts_removed.get("media") or sorted(
            {p for s in sheet_losses for p in s.get("media_removed", ())}
        )
        ext_map = media_ext_losses or _count_media_by_ext(removed_media)
        ext_txt = "、".join(f"{cnt} 张 {ext.upper()}" for ext, cnt in sorted(ext_map.items()))
        parts_txt = _fmt_parts(removed_media)
        inner = "；".join(p for p in (ext_txt, parts_txt) if p)
        detail = f"（{inner}）" if inner else ""
        sh_txt = _fmt_sheets(affected_by_type.get("media", []))
        summary_clauses.append(f"嵌入图片减少 {media_lost_cnt} 张{detail}" + (f"，{sh_txt}" if sh_txt else ""))
    drawings_lost_cnt = pkg_losses.get("drawings") or sum(s.get("drawings_lost", 0) for s in sheet_losses)
    if drawings_lost_cnt > 0:
        removed_drawings = pkg_parts_removed.get("drawings") or sorted(
            {p for s in sheet_losses for p in s.get("drawings_removed", ())}
        )
        parts_txt = _fmt_parts(removed_drawings)
        detail = f"（{parts_txt}）" if parts_txt else ""
        sh_txt = _fmt_sheets(affected_by_type.get("drawings", []))
        summary_clauses.append(f"绘图部件减少 {drawings_lost_cnt} 个{detail}" + (f"，{sh_txt}" if sh_txt else ""))
    charts_lost_cnt = pkg_losses.get("charts") or sum(s.get("charts_lost", 0) for s in sheet_losses)
    if charts_lost_cnt > 0:
        removed_charts = pkg_parts_removed.get("charts") or sorted(
            {p for s in sheet_losses for p in s.get("charts_removed", ())}
        )
        parts_txt = _fmt_parts(removed_charts)
        detail = f"（{parts_txt}）" if parts_txt else "（xl/charts）"
        sh_txt = _fmt_sheets(affected_by_type.get("charts", []))
        summary_clauses.append(f"图表减少 {charts_lost_cnt} 个{detail}" + (f"，{sh_txt}" if sh_txt else ""))
    x14_lost_cnt = pkg_losses.get("x14_cf_total") or sum(s.get("x14_cf_lost", 0) for s in sheet_losses)
    if x14_lost_cnt > 0:
        sh_list = affected_by_type.get("x14_conditional_formatting", [])
        sh_txt = _fmt_sheets(sh_list)
        summary_clauses.append(f"扩展条件格式（x14）减少 {x14_lost_cnt} 处" + (f"，{sh_txt}" if sh_txt else ""))
    elif pkg_losses.get("sheets_with_extlst") or affected_by_type.get("extlst"):
        sh_list = affected_by_type.get("extlst", [])
        sh_txt = _fmt_sheets(sh_list)
        summary_clauses.append("工作表扩展节点（<extLst>）减少" + (f"，{sh_txt}" if sh_txt else ""))
    if pkg_losses.get("data_validations_total"):
        sh_txt = _fmt_sheets(affected_by_type.get("data_validations", []))
        summary_clauses.append(f"数据验证减少 {pkg_losses['data_validations_total']} 条" + (f"，{sh_txt}" if sh_txt else ""))
    if pkg_losses.get("sparklines_total"):
        sh_txt = _fmt_sheets(affected_by_type.get("sparklines", []))
        summary_clauses.append(f"迷你图（sparkline）减少 {pkg_losses['sparklines_total']} 组" + (f"，{sh_txt}" if sh_txt else ""))
    pivots_lost_cnt = pkg_losses.get("pivot_tables") or sum(s.get("pivots_lost", 0) for s in sheet_losses)
    if pivots_lost_cnt > 0:
        sh_txt = _fmt_sheets(affected_by_type.get("pivot_tables", []))
        summary_clauses.append(f"数据透视表减少 {pivots_lost_cnt} 个" + (f"，{sh_txt}" if sh_txt else ""))
    if pkg_losses.get("slicers"):
        summary_clauses.append(f"切片器减少 {pkg_losses['slicers']} 个")
    if pkg_losses.get("threaded_comments"):
        summary_clauses.append(f"线索批注（threadedComments）减少 {pkg_losses['threaded_comments']} 处")
    if pkg_losses.get("vba_project"):
        summary_clauses.append("VBA 宏工程（vbaProject.bin）丢失")
    if pkg_losses.get("external_links"):
        summary_clauses.append(f"外部链接部件（xl/externalLinks）减少 {pkg_losses['external_links']} 个（若为主动清理外链则属预期）")
    if sheets_removed:
        summary_clauses.append(f"原工作表被移除：{'、'.join(sheets_removed)}")

    addition_clauses: list[str] = []
    media_added_cnt = pkg_additions.get("media") or sum(s.get("media_added", 0) for s in sheet_additions)
    if media_added_cnt > 0:
        added_media = pkg_parts_added.get("media") or sorted(
            {p for s in sheet_additions for p in s.get("media_added_parts", ())}
        )
        ext_map = media_ext_additions or _count_media_by_ext(added_media)
        ext_txt = "、".join(f"{cnt} 张 {ext.upper()}" for ext, cnt in sorted(ext_map.items()))
        parts_txt = _fmt_parts(added_media)
        inner = "；".join(p for p in (ext_txt, parts_txt) if p)
        detail = f"（{inner}）" if inner else ""
        sh_txt = _fmt_sheets(added_sheets_by_type.get("media", []))
        addition_clauses.append(f"嵌入图片新增 {media_added_cnt} 张{detail}" + (f"，{sh_txt}" if sh_txt else ""))
    drawings_added_cnt = pkg_additions.get("drawings") or sum(s.get("drawings_added", 0) for s in sheet_additions)
    if drawings_added_cnt > 0:
        added_drawings = pkg_parts_added.get("drawings") or sorted(
            {p for s in sheet_additions for p in s.get("drawings_added_parts", ())}
        )
        parts_txt = _fmt_parts(added_drawings)
        detail = f"（{parts_txt}）" if parts_txt else ""
        sh_txt = _fmt_sheets(added_sheets_by_type.get("drawings", []))
        addition_clauses.append(f"绘图部件新增 {drawings_added_cnt} 个{detail}" + (f"，{sh_txt}" if sh_txt else ""))
    charts_added_cnt = pkg_additions.get("charts") or sum(s.get("charts_added", 0) for s in sheet_additions)
    if charts_added_cnt > 0:
        added_charts = pkg_parts_added.get("charts") or sorted(
            {p for s in sheet_additions for p in s.get("charts_added_parts", ())}
        )
        parts_txt = _fmt_parts(added_charts)
        detail = f"（{parts_txt}）" if parts_txt else "（xl/charts）"
        sh_txt = _fmt_sheets(added_sheets_by_type.get("charts", []))
        addition_clauses.append(f"图表新增 {charts_added_cnt} 个{detail}" + (f"，{sh_txt}" if sh_txt else ""))
    x14_added_cnt = pkg_additions.get("x14_cf_total") or sum(s.get("x14_cf_added", 0) for s in sheet_additions)
    if x14_added_cnt > 0:
        sh_list = added_sheets_by_type.get("x14_conditional_formatting", [])
        sh_txt = _fmt_sheets(sh_list)
        addition_clauses.append(f"扩展条件格式（x14）新增 {x14_added_cnt} 处" + (f"，{sh_txt}" if sh_txt else ""))
    elif pkg_additions.get("sheets_with_extlst") or added_sheets_by_type.get("extlst"):
        sh_list = added_sheets_by_type.get("extlst", [])
        sh_txt = _fmt_sheets(sh_list)
        addition_clauses.append("工作表扩展节点（<extLst>）新增" + (f"，{sh_txt}" if sh_txt else ""))
    if pkg_additions.get("data_validations_total"):
        sh_txt = _fmt_sheets(added_sheets_by_type.get("data_validations", []))
        addition_clauses.append(f"数据验证新增 {pkg_additions['data_validations_total']} 条" + (f"，{sh_txt}" if sh_txt else ""))
    if pkg_additions.get("sparklines_total"):
        sh_txt = _fmt_sheets(added_sheets_by_type.get("sparklines", []))
        addition_clauses.append(f"迷你图（sparkline）新增 {pkg_additions['sparklines_total']} 组" + (f"，{sh_txt}" if sh_txt else ""))
    pivots_added_cnt = pkg_additions.get("pivot_tables") or sum(s.get("pivots_added", 0) for s in sheet_additions)
    if pivots_added_cnt > 0:
        sh_txt = _fmt_sheets(added_sheets_by_type.get("pivot_tables", []))
        addition_clauses.append(f"数据透视表新增 {pivots_added_cnt} 个" + (f"，{sh_txt}" if sh_txt else ""))
    if pkg_additions.get("slicers"):
        addition_clauses.append(f"切片器新增 {pkg_additions['slicers']} 个")
    if pkg_additions.get("threaded_comments"):
        addition_clauses.append(f"线索批注（threadedComments）新增 {pkg_additions['threaded_comments']} 处")
    if pkg_additions.get("vba_project"):
        addition_clauses.append("VBA 宏工程（vbaProject.bin）新增")
    if pkg_additions.get("external_links"):
        addition_clauses.append(f"外部链接部件（xl/externalLinks）新增 {pkg_additions['external_links']} 个")
    if sheets_added:
        addition_clauses.append(f"工作表：{'、'.join(sheets_added)}")

    has_losses = bool(summary_clauses)
    has_additions = bool(addition_clauses)
    scope_note = "（仅比较部件路径和各表的规则数量；数量相同的规则替换、同一部件内的内容变化超出比较范围。）"
    if has_losses:
        summary = "部件路径与各表规则数量对比发现新文件相对原文件有以下减少：" + "；".join(summary_clauses) + "。"
    else:
        summary = "部件路径与各表规则数量对比完成：未发现图片、绘图、图表、扩展条件格式（<extLst>/x14）、数据验证或其他关键部件的路径缺失或数量减少。"
    if addition_clauses:
        summary += " 新增部分：" + "；".join(addition_clauses) + "。"
    summary += scope_note

    return {
        "status": "ok",
        "orig_file": str(p_orig),
        "new_file": str(p_new),
        "has_losses": has_losses,
        "has_additions": has_additions,
        "summary": summary,
        "orig_counts": oc,
        "new_counts": nc,
        "package_losses": pkg_losses,
        "package_additions": pkg_additions,
        "package_parts_removed": pkg_parts_removed,
        "package_parts_added": pkg_parts_added,
        "media_ext_losses": media_ext_losses,
        "media_ext_additions": media_ext_additions,
        "sheets_removed": sheets_removed,
        "sheets_added": sheets_added,
        "affected_sheets_by_type": dict(affected_by_type),
        "added_sheets_by_type": dict(added_sheets_by_type),
        "sheet_losses": sheet_losses,
        "sheet_additions": sheet_additions,
    }


# ---------------------------------------------------------------------------
# 7. Plain Model Lineage Bookkeeping (`model_lineage.json`)
# ---------------------------------------------------------------------------


def file_sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def record_model_lineage(
    lineage_path: str | Path,
    *,
    output_path: str | Path,
    baseline_path: str | Path | None = None,
    profile_path: str | Path | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Append a plain bookkeeping entry (input, output, hashes, timestamp) to ``model_lineage.json``."""
    lp = Path(lineage_path)
    if lp.is_file():
        try:
            data = json.loads(lp.read_text(encoding="utf-8"))
        except Exception:
            data = {"records": []}
    else:
        data = {"records": []}

    out_p = Path(output_path)
    base_p = Path(baseline_path) if baseline_path else None
    entry = {
        "input_file": str(baseline_path) if baseline_path else None,
        "input_sha256": file_sha256(base_p) if (base_p and base_p.is_file()) else None,
        "output_file": str(output_path),
        "output_sha256": file_sha256(out_p) if out_p.is_file() else None,
        "profile_file": str(profile_path) if profile_path else None,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    if note:
        entry["note"] = note

    records = list(data.get("records") or [])
    records.append(entry)
    data["latest"] = entry
    data["records"] = records

    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return data


def load_model_lineage(lineage_path: str | Path) -> dict[str, Any]:
    return json.loads(Path(lineage_path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 7b. Surgical View & Section-Fill Repair (`fix-view`)
# ---------------------------------------------------------------------------


def _sheet_part_map_from_payload(payload: dict[str, bytes]) -> dict[str, str]:
    """Map worksheet name -> OOXML zip path (e.g. ``xl/worksheets/sheet1.xml``)."""
    wb_raw = payload.get("xl/workbook.xml")
    rels_raw = payload.get("xl/_rels/workbook.xml.rels")
    if not wb_raw or not rels_raw:
        return {}
    wb_root = etree.fromstring(wb_raw, _XML_PARSER)
    rels_root = etree.fromstring(rels_raw, _XML_PARSER)
    targets = {
        str(r.get("Id") or ""): str(r.get("Target") or "")
        for r in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship")
    }
    out: dict[str, str] = {}
    for sh in wb_root.iter(f"{{{_SML_NS}}}sheet"):
        sname = sh.get("name") or ""
        rid = sh.get(f"{{{_REL_DOC_NS}}}id") or ""
        tgt = targets.get(rid, "")
        if not sname or not tgt:
            continue
        part = tgt.lstrip("/") if tgt.startswith("/") else posixpath.normpath(posixpath.join("xl", tgt))
        if part in payload:
            out[sname] = part
    return out


def _col_index_from_cell_ref(ref: str | None) -> int | None:
    if not ref:
        return None
    m = _CELL_REF_RE.match(ref)
    if not m:
        return None
    return column_index_from_string(m.group(1).upper())


def _col_style_ranges_from_sheet_xml(sheet_root: etree._Element) -> list[tuple[int, int, int]]:
    """Read ``<cols>/<col min="..." max="..." style="..."/>`` into ``[(c_min, c_max, xf_idx), ...]``."""
    out: list[tuple[int, int, int]] = []
    cols_el = sheet_root.find(f"{{{_SML_NS}}}cols")
    if cols_el is None:
        return out
    for col_el in cols_el.findall(f"{{{_SML_NS}}}col"):
        st = col_el.get("style")
        if not st or not st.isdigit():
            continue
        st_idx = int(st)
        c_min = int(col_el.get("min") or 1)
        c_max = int(col_el.get("max") or c_min)
        if c_max < c_min:
            c_max = c_min
        out.append((c_min, c_max, st_idx))
    return out


def _lookup_col_style_xf(
    col_styles: list[tuple[int, int, int]] | dict[int, int],
    col_i: int,
) -> int | None:
    if isinstance(col_styles, dict):
        return col_styles.get(col_i)
    for c_min, c_max, st_idx in reversed(col_styles):
        if c_min <= col_i <= c_max:
            return st_idx
    return None


def _patch_section_row_xml(
    sheet_root: etree._Element,
    styles_root: etree._Element,
    row_idx: int,
    last_data_col: int,
    *,
    merge_masters: dict[tuple[int, int], tuple[int, int]],
    xf_fill_cache: dict[tuple[int, str], int],
    col_style_map: list[tuple[int, int, int]] | dict[int, int] | None = None,
) -> int:
    """Extend column A's ``fillId`` across ``1..last_data_col`` on ``row_idx`` via XML.

    Uses each target cell's effective base style (cell ``s`` -> row ``s`` -> col ``style`` -> 0)
    and replaces only fill. Skips all merged-range interior cells (same-row and cross-row)
    without creating or modifying ``<c>``. Returns the number of cells created or updated.
    """
    sheet_data = sheet_root.find(f"{{{_SML_NS}}}sheetData")
    if sheet_data is None:
        return 0
    row_el: etree._Element | None = None
    for cand_r in sheet_data.findall(f"{{{_SML_NS}}}row"):
        if cand_r.get("r") == str(row_idx):
            row_el = cand_r
            break
    if row_el is None:
        return 0

    cell_xfs = styles_root.find(f"{{{_SML_NS}}}cellXfs")
    if cell_xfs is None:
        return 0
    xf_list = list(cell_xfs.findall(f"{{{_SML_NS}}}xf"))
    if not xf_list:
        return 0

    existing_by_col: dict[int, etree._Element] = {}
    for c_el in row_el.findall(f"{{{_SML_NS}}}c"):
        ci = _col_index_from_cell_ref(c_el.get("r"))
        if ci is not None:
            existing_by_col[ci] = c_el

    a_el = existing_by_col.get(1)
    if a_el is None:
        return 0
    a_xf_idx = int(a_el.get("s") or 0)
    if not (0 <= a_xf_idx < len(xf_list)):
        return 0
    a_xf = xf_list[a_xf_idx]
    sec_fill_id = a_xf.get("fillId")
    if not sec_fill_id or sec_fill_id == "0":
        return 0

    row_cf = (row_el.get("customFormat") or "").lower() in ("1", "true")
    row_s_raw = row_el.get("s")
    row_default_s = int(row_s_raw) if (row_cf and row_s_raw and row_s_raw.isdigit()) else None
    col_styles = col_style_map if col_style_map is not None else _col_style_ranges_from_sheet_xml(sheet_root)

    def _effective_base_xf(col_i: int, c_el: etree._Element | None) -> int:
        if c_el is not None:
            cs = c_el.get("s")
            if cs and cs.isdigit():
                return int(cs)
        if row_default_s is not None:
            return row_default_s
        col_xf = _lookup_col_style_xf(col_styles, col_i)
        if col_xf is not None:
            return col_xf
        return 0

    def _get_or_create_xf_with_fill(base_idx: int, fill_id: str) -> int:
        nonlocal xf_list
        if 0 <= base_idx < len(xf_list):
            cur_xf = xf_list[base_idx]
            if cur_xf.get("fillId") == fill_id and cur_xf.get("applyFill") != "0":
                return base_idx
        key = (base_idx, fill_id)
        if key in xf_fill_cache:
            return xf_fill_cache[key]
        src_xf = xf_list[base_idx] if 0 <= base_idx < len(xf_list) else xf_list[0]
        new_xf = copy.deepcopy(src_xf)
        new_xf.set("fillId", fill_id)
        new_xf.set("applyFill", "1")
        cell_xfs.append(new_xf)
        xf_list.append(new_xf)
        new_idx = len(xf_list) - 1
        cell_xfs.set("count", str(len(xf_list)))
        xf_fill_cache[key] = new_idx
        return new_idx

    cells_changed = 0
    new_cells_by_col: dict[int, etree._Element] = {}

    for col_i in range(2, last_data_col + 1):
        # Skip EVERY merged-range interior cell (same-row and cross-row): never create or alter <c>.
        if (row_idx, col_i) in merge_masters:
            continue
        if col_i in existing_by_col:
            c_el = existing_by_col[col_i]
            base_s = _effective_base_xf(col_i, c_el)
            new_s = _get_or_create_xf_with_fill(base_s, sec_fill_id)
            if c_el.get("s") != str(new_s):
                c_el.set("s", str(new_s))
                cells_changed += 1
        else:
            base_s = _effective_base_xf(col_i, None)
            new_s = _get_or_create_xf_with_fill(base_s, sec_fill_id)
            new_c = etree.Element(
                f"{{{_SML_NS}}}c",
                r=f"{get_column_letter(col_i)}{row_idx}",
                s=str(new_s),
            )
            new_cells_by_col[col_i] = new_c
            cells_changed += 1

    if new_cells_by_col:
        # Rebuild <row> children in strictly ascending column order (preserve non-<c> children if any)
        all_cells: list[tuple[int, etree._Element]] = []
        trailing: list[etree._Element] = []
        for child in list(row_el):
            row_el.remove(child)
            if child.tag == f"{{{_SML_NS}}}c":
                ci = _col_index_from_cell_ref(child.get("r"))
                all_cells.append((ci if ci is not None else 10**9, child))
            else:
                trailing.append(child)
        for ci, c_el in new_cells_by_col.items():
            all_cells.append((ci, c_el))
        all_cells.sort(key=lambda kv: kv[0])
        for _, c_el in all_cells:
            row_el.append(c_el)
        for tr_el in trailing:
            row_el.append(tr_el)

    spans = row_el.get("spans")
    if spans and ":" in spans:
        parts = spans.split(":")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit() and int(parts[1]) < last_data_col:
            row_el.set("spans", f"{parts[0]}:{last_data_col}")

    return cells_changed


def fix_workbook_view(
    in_path: str | Path,
    out_path: str | Path,
    *,
    sheets: list[str] | None = None,
) -> dict[str, Any]:
    """Repair freeze panes, viewport scroll positions, and partial section-row fills.

    Only sheets that already have a frozen pane (``state`` in ``"frozen"`` / ``"frozenSplit"``)
    have their freeze line and scroll view adjusted; split-window and unfrozen sheets keep
    their existing views untouched. Surgically patches only ``<sheetViews>`` and section-row
    fill styles in OOXML so all formulas, cached values, drawings, and untouched sheets remain
    verbatim. Input file stays read-only.
    """
    src = Path(in_path).expanduser().resolve()
    dst = Path(out_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Input workbook not found: {src}")
    if _paths_refer_to_same_file(src, dst):
        raise ValueError(f"Output path ({dst}) must differ from input path ({src})")

    palette = extract_theme_palette(src)
    with zipfile.ZipFile(src, "r") as zf:
        infos = zf.infolist()
        payload = {zi.filename: zf.read(zi.filename) for zi in infos}

    part_map = _sheet_part_map_from_payload(payload)
    styles_raw = payload.get("xl/styles.xml")
    styles_root = etree.fromstring(styles_raw, _XML_PARSER) if styles_raw else None
    styles_changed = False
    xf_fill_cache: dict[tuple[int, str], int] = {}

    target_filter = set(sheets) if sheets else None
    sheet_reports: dict[str, Any] = {}

    wb = openpyxl.load_workbook(src, data_only=False)
    try:
        for ws in wb.worksheets:
            sname = ws.title
            if target_filter is not None and sname not in target_filter:
                continue
            if (ws.sheet_state or "visible") != "visible":
                continue
            part = part_map.get(sname)
            if not part or part not in payload:
                continue

            struct = _detect_sheet_period_structure(ws)
            last_col = int(struct["last_data_col"] or 0)
            if last_col == 0:
                continue  # blank divider sheet — leave untouched

            hdr_row = struct["header_row"]
            lbl_cols = struct["label_col_count"]
            sh_root = etree.fromstring(payload[part], _XML_PARSER)
            sh_changed = False

            # Only repair freeze line & viewport scroll on sheets that are already frozen
            view_info: dict[str, Any] | None = None
            if _has_frozen_pane(ws):
                cur_x, cur_y = read_freeze_splits(ws)
                new_x, new_y = cur_x, cur_y
                if hdr_row is not None and lbl_cols is not None:
                    if cur_x > lbl_cols:
                        new_x = lbl_cols
                    if cur_y > hdr_row:
                        new_y = hdr_row
                if new_x > 0 or new_y > 0:
                    tl_cell, act_cell = compute_view_scroll_cells(ws, new_x, new_y, structure=struct)
                    patch_sheet_view_xml(sh_root, new_x, new_y, tl_cell, act_cell)
                    sh_changed = True
                    view_info = {
                        "old_splits": [cur_x, cur_y],
                        "new_splits": [new_x, new_y],
                        "freeze_cell": splits_to_freeze_cell(new_x, new_y),
                        "top_left_cell": tl_cell,
                        "active_cell": act_cell,
                    }

            # Fix partial section header row fills across A..section_end_col
            sec_rows = detect_section_header_rows(
                ws,
                palette,
                header_row=hdr_row or 1,
                structure=struct,
            )
            merge_masters = _build_merge_master_map(ws)
            col_style_map = _col_style_ranges_from_sheet_xml(sh_root)
            fixed_sections: list[dict[str, Any]] = []
            if styles_root is not None:
                for sec in sec_rows:
                    sec_end_col = int(sec["last_data_col"] or 0)
                    if sec["is_full"] or sec_end_col <= 1:
                        continue
                    changed_cnt = _patch_section_row_xml(
                        sh_root,
                        styles_root,
                        int(sec["row"]),
                        sec_end_col,
                        merge_masters=merge_masters,
                        xf_fill_cache=xf_fill_cache,
                        col_style_map=col_style_map,
                    )
                    if changed_cnt > 0:
                        sh_changed = True
                        styles_changed = True
                        fixed_sections.append({
                            "row": sec["row"],
                            "title": sec["title"],
                            "fill_rgb": sec["fill_rgb"],
                            "before_cols": sec["filled_cols"],
                            "after_cols": sec["expected_cols"],
                            "end_col": sec_end_col,
                        })

            if sh_changed:
                payload[part] = etree.tostring(
                    sh_root, xml_declaration=True, encoding="UTF-8", standalone=True
                )
                sheet_reports[sname] = {
                    "view": view_info,
                    "fixed_sections": fixed_sections,
                }
    finally:
        wb.close()

    if styles_changed and styles_root is not None:
        payload["xl/styles.xml"] = etree.tostring(
            styles_root, xml_declaration=True, encoding="UTF-8", standalone=True
        )

    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.fixview.tmp")
    try:
        with zipfile.ZipFile(tmp, "w") as zout:
            for zi in infos:
                zi_copy = copy.copy(zi)
                zout.writestr(zi_copy, payload[zi.filename])
        os.replace(tmp, dst)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise

    total_sec_fixed = sum(len(v.get("fixed_sections") or []) for v in sheet_reports.values())
    return {
        "status": "ok",
        "input": str(src),
        "output": str(dst),
        "sheets_updated": len(sheet_reports),
        "sections_fixed": total_sec_fixed,
        "sheets": sheet_reports,
    }


# ---------------------------------------------------------------------------
# 8. CLI Entrypoint
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Mechanical Excel style profiler, parts-diff, fix-view, and model_lineage.json recorder."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_prof = sub.add_parser("profile", help="Extract observed style profile JSON from an existing workbook")
    p_prof.add_argument("workbook", help="Source .xlsx workbook (read-only)")
    p_prof.add_argument("--out", help="Optional output JSON path")

    p_diff = sub.add_parser(
        "parts-diff",
        help="Compare OOXML parts (media, drawings, charts, externalLinks, <extLst>/x14, data validations) between two workbooks",
    )
    p_diff.add_argument("orig_workbook", help="Original baseline .xlsx workbook (read-only)")
    p_diff.add_argument("new_workbook", help="New/edited .xlsx workbook (read-only)")
    p_diff.add_argument("--out", help="Optional output JSON path")

    p_fix = sub.add_parser(
        "fix-view",
        help="Fix freeze panes, viewport scroll position, and full-row section header fills without altering other content",
    )
    p_fix.add_argument("workbook", help="Source .xlsx workbook (read-only)")
    p_fix.add_argument("--out", required=True, help="Output .xlsx path (must differ from input)")
    p_fix.add_argument(
        "--sheets",
        default=None,
        help="Optional comma-separated sheet names to limit repair scope",
    )

    p_lin = sub.add_parser("lineage", help="Record input/output paths, hashes, and timestamp in model_lineage.json")
    p_lin.add_argument("--file", required=True, help="Path to model_lineage.json")
    p_lin.add_argument("--output", required=True, help="Output .xlsx path")
    p_lin.add_argument("--baseline", default=None, help="Optional input baseline .xlsx path")
    p_lin.add_argument("--profile", default=None, help="Optional style_profile.json path")
    p_lin.add_argument("--note", default=None, help="Optional note")

    return parser


def _paths_refer_to_same_file(p1: Path, p2: Path) -> bool:
    """Return True if ``p1`` and ``p2`` resolve to the same path or existing inode."""
    try:
        if p1.resolve() == p2.resolve():
            return True
    except OSError:
        pass
    try:
        if p1.exists() and p2.exists() and os.path.samefile(p1, p2):
            return True
    except OSError:
        pass
    return False


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.cmd == "profile":
        prof = profile_workbook_style(args.workbook)
        text = json.dumps(prof, indent=2, ensure_ascii=False)
        if args.out:
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(text + "\n", encoding="utf-8")
            print(json.dumps({
                "status": "ok",
                "out": str(out_p),
                "source": prof.get("source"),
                "sheet_count": prof.get("sheet_count", 0),
                "fallback_reason": prof.get("fallback_reason"),
            }, ensure_ascii=False))
        else:
            print(text)
        return 0

    if args.cmd == "parts-diff":
        if args.out:
            out_p = Path(args.out)
            orig_p = Path(args.orig_workbook)
            new_p = Path(args.new_workbook)
            if _paths_refer_to_same_file(out_p, orig_p) or _paths_refer_to_same_file(out_p, new_p):
                print(json.dumps({
                    "status": "error",
                    "message": f"拒绝写入：--out 目标路径（{out_p}）与输入工作簿相同，已中止以避免覆盖输入文件。",
                }, ensure_ascii=False))
                return 1
        diff = diff_workbook_parts(args.orig_workbook, args.new_workbook)
        text = json.dumps(diff, indent=2, ensure_ascii=False)
        if args.out and diff.get("status") == "ok":
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(text + "\n", encoding="utf-8")
            print(json.dumps({
                "status": "ok",
                "out": str(out_p),
                "has_losses": diff.get("has_losses", False),
                "has_additions": diff.get("has_additions", False),
                "summary": diff.get("summary", ""),
            }, ensure_ascii=False))
        else:
            print(text)
        return 0 if diff.get("status") == "ok" else 1

    if args.cmd == "fix-view":
        in_p = Path(args.workbook)
        out_p = Path(args.out)
        if _paths_refer_to_same_file(out_p, in_p):
            print(json.dumps({
                "status": "error",
                "message": f"拒绝写入：--out 目标路径（{out_p}）与输入工作簿相同，请指定新的版本路径。",
            }, ensure_ascii=False))
            return 1
        sheet_list = (
            [s.strip() for s in args.sheets.split(",") if s.strip()]
            if args.sheets
            else None
        )
        res = fix_workbook_view(in_p, out_p, sheets=sheet_list)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "lineage":
        res = record_model_lineage(
            args.file,
            output_path=args.output,
            baseline_path=args.baseline,
            profile_path=args.profile,
            note=args.note,
        )
        print(json.dumps(res["latest"], indent=2, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
