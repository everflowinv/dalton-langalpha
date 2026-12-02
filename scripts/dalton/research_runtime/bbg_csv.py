"""Shared host-side parser for Bloomberg terminal export CSV (`bbg_data_latest.csv`).

Used by both the sentiment dashboard (`sentiment_dashboard_cli.py`) and the
read-only research-host Bloomberg connector (`host_connectors/bbg.py`).

CSV column layout follows Bloomberg Excel paired columns:
  `<Code>, <Field>, [blank spacer], <Code>, <Field>, ...`
where repeated security codes or field names may appear either verbatim in raw
exports (`GSPUCYDE Index, Last Price, , GSPUCYDE Index, RSI 14D`) or with
pandas deduplication suffixes (`GSPUCYDE Index.1`, `Last Price.1`).
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date, datetime
import io
import math
from pathlib import Path
import re
from typing import Any, Sequence

BBG_STALE_DAYS = 4

_DUP_SUFFIX_RE = re.compile(r"\.\d+$")
_ISO_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:$|[T\s])")
_FALLBACK_DATE_FORMATS: tuple[str, ...] = (
    "%Y/%m/%d",
    "%m/%d/%Y",
    "%Y-%m-%d %H:%M:%S",
    "%Y/%m/%d %H:%M:%S",
    "%m/%d/%Y %H:%M:%S",
    "%m/%d/%y",
    "%d-%b-%Y",
    "%d-%b-%y",
)


def strip_dup_suffix(header: str) -> str:
    """Strip pandas-style numeric deduplication suffix (e.g. `.1`) from a column header."""
    return _DUP_SUFFIX_RE.sub("", str(header or "").strip()).strip()


def _is_spacer_header(header: str) -> bool:
    cleaned = str(header or "").strip()
    return not cleaned or cleaned.startswith("Unnamed:")


def parse_bbg_date(raw: Any) -> str | None:
    """Parse a Bloomberg CSV date cell into an ISO `YYYY-MM-DD` string, or `None`."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    m = _ISO_DATE_PREFIX_RE.match(text)
    if m:
        candidate = m.group(1)
        try:
            return date.fromisoformat(candidate).isoformat()
        except ValueError:
            return None
    for fmt in _FALLBACK_DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def parse_bbg_float(raw: Any) -> float | None:
    """Parse a Bloomberg CSV numeric cell into a finite float, or `None`."""
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text or text.lower() in ("none", "nan", "null", "na", "n/a"):
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def normalize_bbg_code_token(raw: str) -> str:
    return strip_dup_suffix(raw).strip().lower()


def match_bbg_code(series_code: str, requested_codes: Sequence[str]) -> bool:
    """Return True if `series_code` matches any requested code (exact or leading ticker token)."""
    if not requested_codes:
        return True
    norm_series = normalize_bbg_code_token(series_code)
    lead_token = norm_series.split()[0] if norm_series else ""
    for req in requested_codes:
        norm_req = normalize_bbg_code_token(req)
        if not norm_req:
            continue
        if norm_req == norm_series or (lead_token and norm_req == lead_token):
            return True
    return False


def match_bbg_field(series_field: str, requested_fields: Sequence[str]) -> bool:
    """Return True if `series_field` matches any requested field (case-insensitive)."""
    if not requested_fields:
        return True
    norm_field = strip_dup_suffix(series_field).strip().lower()
    for req in requested_fields:
        norm_req = strip_dup_suffix(req).strip().lower()
        if norm_req and norm_req == norm_field:
            return True
    return False


@dataclass(frozen=True)
class BbgSeries:
    """One paired (date, value) time series parsed from `bbg_data_latest.csv`."""

    code: str
    field: str
    date_col: str
    value_col: str
    date_col_idx: int
    value_col_idx: int
    points: tuple[tuple[str, float], ...]

    @property
    def count(self) -> int:
        return len(self.points)

    @property
    def first_date(self) -> str | None:
        return self.points[0][0] if self.points else None

    @property
    def latest_date(self) -> str | None:
        return self.points[-1][0] if self.points else None

    def filter_points(
        self,
        *,
        start: str | None = None,
        end: str | None = None,
    ) -> list[tuple[str, float]]:
        out: list[tuple[str, float]] = []
        for d, v in self.points:
            if start and d < start:
                continue
            if end and d > end:
                continue
            out.append((d, v))
        return out


def parse_bbg_csv_rows(rows: Sequence[Sequence[str]]) -> list[BbgSeries]:
    """Parse pre-read CSV rows using Bloomberg paired-column rules."""
    if not rows:
        return []
    raw_headers = [str(cell).strip() for cell in rows[0]]
    data_rows = rows[1:]

    pairs: list[tuple[int, int, str, str]] = []
    idx = 0
    total_cols = len(raw_headers)
    while idx < total_cols:
        if _is_spacer_header(raw_headers[idx]):
            idx += 1
            continue
        if idx + 1 < total_cols and not _is_spacer_header(raw_headers[idx + 1]):
            pairs.append((idx, idx + 1, raw_headers[idx], raw_headers[idx + 1]))
            idx += 2
        else:
            idx += 1

    series_list: list[BbgSeries] = []
    for d_idx, v_idx, raw_d_col, raw_v_col in pairs:
        pts: list[tuple[str, float]] = []
        for row in data_rows:
            if len(row) <= d_idx or len(row) <= v_idx:
                continue
            d_iso = parse_bbg_date(row[d_idx])
            if d_iso is None:
                continue
            val = parse_bbg_float(row[v_idx])
            if val is None:
                continue
            pts.append((d_iso, val))
        pts.sort(key=lambda item: item[0])
        series_list.append(
            BbgSeries(
                code=strip_dup_suffix(raw_d_col),
                field=strip_dup_suffix(raw_v_col),
                date_col=raw_d_col,
                value_col=raw_v_col,
                date_col_idx=d_idx,
                value_col_idx=v_idx,
                points=tuple(pts),
            )
        )
    return series_list


def parse_bbg_csv(path: Path | str) -> list[BbgSeries]:
    """Read and parse a Bloomberg paired-column CSV file from disk."""
    csv_path = Path(path)
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh))
    return parse_bbg_csv_rows(rows)


def format_bbg_series_csv(
    series_items: Sequence[tuple[BbgSeries, Sequence[tuple[str, float]]]],
) -> str:
    """Format selected `(BbgSeries, filtered_points)` pairs into paired-column CSV text."""
    if not series_items:
        return ""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    header: list[str] = []
    for item, _pts in series_items:
        header.extend([item.code, item.field])
    writer.writerow(header)
    max_len = max((len(pts) for _item, pts in series_items), default=0)
    for row_idx in range(max_len):
        row: list[Any] = []
        for _item, pts in series_items:
            if row_idx < len(pts):
                row.extend([pts[row_idx][0], pts[row_idx][1]])
            else:
                row.extend(["", ""])
        writer.writerow(row)
    return buf.getvalue()


__all__ = [
    "BBG_STALE_DAYS",
    "BbgSeries",
    "format_bbg_series_csv",
    "match_bbg_code",
    "match_bbg_field",
    "normalize_bbg_code_token",
    "parse_bbg_csv",
    "parse_bbg_csv_rows",
    "parse_bbg_date",
    "parse_bbg_float",
    "strip_dup_suffix",
]
