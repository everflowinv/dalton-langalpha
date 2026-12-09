#!/usr/bin/env python3
"""Structured actuals autofill CLI for financial modeling (P2).

Step 2 implements the ``snapshot`` subcommand: normalizes raw disclosure files
stored in the workspace (structured XBRL JSON exports and press-release / filing
tables in Markdown pipe-table or HTML ``<table>`` format) into a unified
deterministic snapshot at ``data/actuals/<TICKER>/<PERIOD>.snapshot.json``.

Step 3 implements the ``map`` subcommand: maps model rows (``role: fill`` and
``role: check``) to disclosure concepts/table rows via historical value matching
plus generic bilingual label similarity, infers missing sheet monetary units via
``model_basis.py``, re-verifies existing confirmed mappings on reuse, writes
``data/actuals/<TICKER>/mapping.json``, and emits an optional Markdown report.

Step 4 implements the ``plan``, ``verify``, and ``status`` subcommands:
- ``plan``: read-only edit plan generator emitting ``model_edit.py apply`` JSON
  and a Markdown fill report (with quarterly flow derivation, unit/percent
  conversion, existing-value conflict checks, header suffix stripping, and
  derived citation notes).
- ``verify``: read-only post-recalc subtotal/total check comparing ``role: check``
  rows against disclosed totals and appending results to the fill report.
- ``status``: read-only model freshness, basis, and mapping status summary.

Standalone standard-library script: reads workspace files only, contains no
deployment-profile or capability checks, and makes no network calls.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date, timedelta
import hashlib
from html.parser import HTMLParser
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any

SCHEMA_VERSION = 1

_VALID_SPANS = frozenset({"3M", "6M", "9M", "12M", "instant"})
_VALID_VALUE_KINDS = frozenset({"money", "per_share", "shares", "count", "percent"})

# ---------------------------------------------------------------------------
# Generic date, period, unit, currency, and number parsing helpers
# ---------------------------------------------------------------------------

_MONTH_FULL_NAMES: tuple[tuple[str, int], ...] = (
    ("january", 1),
    ("february", 2),
    ("march", 3),
    ("april", 4),
    ("may", 5),
    ("june", 6),
    ("july", 7),
    ("august", 8),
    ("september", 9),
    ("october", 10),
    ("november", 11),
    ("december", 12),
)

_MONTH_ABBREV_MAP: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "sept": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}

_CN_MONTH_SPAN_MAP: dict[str, str] = {
    "三": "3M",
    "3": "3M",
    "六": "6M",
    "6": "6M",
    "九": "9M",
    "9": "9M",
    "十二": "12M",
    "12": "12M",
}

_SPAN_TO_MONTHS: dict[str, int] = {
    "3M": 3,
    "6M": 6,
    "9M": 9,
    "12M": 12,
}


def _clean_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def _unescape_md(text: str) -> str:
    """Remove common Markdown backslash escapes such as ``\\(``, ``\\)``, ``\\-``, ``\\.``."""
    return re.sub(r"\\([\\`*_{}\[\]()#+\-.!|])", r"\1", text)


def _parse_month_token(tok: str) -> int | None:
    raw = tok.strip().strip(",.").lower()
    if not raw:
        return None
    if raw in _MONTH_ABBREV_MAP:
        return _MONTH_ABBREV_MAP[raw]
    for name, m in _MONTH_FULL_NAMES:
        if raw == name:
            return m
    return None


def _parse_iso_date(raw: Any) -> date | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()[:10]
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _effective_year_month(end_d: date) -> tuple[int, int]:
    """Normalize 52/53-week period end dates spilling up to 6 days into the next month."""
    if end_d.day <= 6:
        shifted = end_d - timedelta(days=7)
        return shifted.year, shifted.month
    return end_d.year, end_d.month


def _start_date_for_span(end_d: date, months: int) -> date:
    eff_y, eff_m = _effective_year_month(end_d)
    total_m = eff_y * 12 + (eff_m - 1) - (months - 1)
    return date(total_m // 12, total_m % 12 + 1, 1)


def _month_last_day(year: int, month: int) -> date:
    if month == 12:
        return date(year, 12, 31)
    return date(year, month + 1, 1) - timedelta(days=1)


def _span_from_days(days: int) -> str | None:
    if 70 <= days <= 110:
        return "3M"
    if 160 <= days <= 200:
        return "6M"
    if 250 <= days <= 295:
        return "9M"
    if 345 <= days <= 385:
        return "12M"
    return None


def _ytd_months_for_end(end_d: date, fye_month: int) -> int | None:
    _, eff_m = _effective_year_month(end_d)
    elapsed = (eff_m - fye_month - 1) % 12 + 1
    return elapsed if elapsed in (3, 6, 9, 12) else None


def _make_period_dict(
    *,
    period_type: str,
    start: str | None,
    end: str,
    span: str,
) -> dict[str, Any]:
    return {
        "type": period_type,
        "start": start if period_type == "duration" else None,
        "end": end,
        "span": span,
    }


def _normalize_number(val: Any) -> int | float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return None
        if val == 0.0:
            return 0.0
        return val
    return None


# Known currency normalization (strict: never guesses USD from bare '$' or unknown dollar adjectives)
_UNKNOWN_DOLLAR_ADJECTIVES = frozenset(
    {
        "canadian",
        "australian",
        "zealand",
        "namibian",
        "jamaican",
        "bermudian",
        "fijian",
        "liberian",
        "barbadian",
        "bahamian",
        "belize",
        "brunei",
        "caribbean",
        "guyana",
        "surinamese",
        "trinidad",
        "zimbabwean",
    }
)

_UNKNOWN_CURRENCY_NOUNS_RE = re.compile(
    r"\b(?:reais|pesos?|rupees?|kronor|kroner|zloty|forints?|ringgit|baht|rupiah|rands?|shekels?|dirhams?|riyals?|lira|rubles?)\b",
    re.IGNORECASE,
)

# Dollar-sign currency families scanned across a document to detect bare-'$' ambiguity
_DOC_DOLLAR_FAMILY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("USD", re.compile(r"(?:^|[^a-z])(?:us\$|usd|u\.s\.\s*dollars?|united\s+states\s+dollars?)(?:$|[^a-z])", re.IGNORECASE)),
    ("HKD", re.compile(r"(?:^|[^a-z])(?:hk\$|hkd|hong\s+kong\s+dollars?)(?:$|[^a-z])", re.IGNORECASE)),
    ("CAD", re.compile(r"(?:^|[^a-z])(?:c\$|ca\$|cad|canadian\s+dollars?)(?:$|[^a-z])", re.IGNORECASE)),
    ("AUD", re.compile(r"(?:^|[^a-z])(?:a\$|au\$|aud|australian\s+dollars?)(?:$|[^a-z])", re.IGNORECASE)),
    ("SGD", re.compile(r"(?:^|[^a-z])(?:s\$|sg\$|sgd|singapore\s+dollars?)(?:$|[^a-z])", re.IGNORECASE)),
    ("TWD", re.compile(r"(?:^|[^a-z])(?:nt\$|twd|ntd|new\s+taiwan\s+dollars?)(?:$|[^a-z])", re.IGNORECASE)),
    ("NZD", re.compile(r"(?:^|[^a-z])(?:nz\$|nzd|new\s+zealand\s+dollars?)(?:$|[^a-z])", re.IGNORECASE)),
)

# Generic prefixed-dollar marker pattern (US$, HK$, MX$, C$, A$, NT$, S$, R$, etc.)
_PREFIXED_DOLLAR_RE = re.compile(r"(?:^|[^A-Za-z0-9])([A-Za-z]{1,3}\$)")
_KNOWN_PREFIXED_DOLLARS = frozenset({"us$", "hk$", "s$", "nt$"})


def _detect_doc_dollar_families(text: str) -> set[str]:
    found: set[str] = set()
    for code, pat in _DOC_DOLLAR_FAMILY_PATTERNS:
        if pat.search(text):
            found.add(code)
    for m in _PREFIXED_DOLLAR_RE.finditer(text):
        found.add(f"PREFIX:{m.group(1).upper()}")
    return found


def _detect_unknown_currency_phrase(text: str) -> str | None:
    """Return an unrecognized currency phrase if present in a table title/header."""
    clean = _clean_ws(_unescape_md(text))
    if not clean:
        return None
    for m in re.finditer(r"\b([A-Za-z]+)\s+dollars?\b", clean, re.IGNORECASE):
        adj = m.group(1).lower()
        if adj in _UNKNOWN_DOLLAR_ADJECTIVES:
            return m.group(0)
    m_noun = _UNKNOWN_CURRENCY_NOUNS_RE.search(clean)
    if m_noun:
        return m_noun.group(0)
    for m_pd in _PREFIXED_DOLLAR_RE.finditer(clean):
        tok = m_pd.group(1)
        if tok.lower() not in _KNOWN_PREFIXED_DOLLARS:
            return tok
    if re.search(r"(?:^|[^a-z])(?:cad|aud|nzd|mxn|brl|inr|sek|nok|dkk|pln|myr|thb|idr|zar|ils|aed|sar|try|rub)(?:$|[^a-z])", clean, re.IGNORECASE):
        m_code = re.search(
            r"\b(?:cad|aud|nzd|mxn|brl|inr|sek|nok|dkk|pln|myr|thb|idr|zar|ils|aed|sar|try|rub)\b",
            clean,
            re.IGNORECASE,
        )
        return m_code.group(0) if m_code else "unknown"
    return None


def _normalize_currency(raw: Any) -> str | None:
    """Normalize explicit currency token to 3-letter ISO 4217 code (CNY for RMB/人民币).

    Never guesses USD from bare ``$`` or from non-US ``<Country> dollars``.
    """
    s = _unescape_md(str(raw or "").replace("\xa0", " ")).strip()
    if not s:
        return None
    head = s.split("/", 1)[0].strip()
    low = head.lower()
    if _detect_unknown_currency_phrase(head) is not None:
        return None
    if re.search(r"(?:^|[^a-z])(hkd|hk\$|hong\s+kong\s+dollars?)(?:$|[^a-z])", low) or "港元" in head or "港币" in head:
        return "HKD"
    if (
        re.search(r"(?:^|[^a-z])(usd|us\$|u\.s\.\s*dollars?|united\s+states\s+dollars?)(?:$|[^a-z])", low)
        or "美元" in head
        or "美金" in head
    ):
        return "USD"
    if re.search(r"(?:^|[^a-z])(rmb|cny|renminbi)(?:$|[^a-z])", low) or "人民币" in head or "人民幣" in head:
        return "CNY"
    if re.search(r"(?:^|[^a-z])(eur|euros?)(?:$|[^a-z])", low) or "€" in head or "欧元" in head:
        return "EUR"
    if re.search(r"(?:^|[^a-z])(gbp|sterling)(?:$|[^a-z])", low) or "£" in head or "英镑" in head:
        return "GBP"
    if re.search(r"(?:^|[^a-z])(jpy|yen)(?:$|[^a-z])", low) or "日元" in head:
        return "JPY"
    m_other = re.search(r"(?:^|[^a-z])(sgd|twd|ntd|krw|chf)(?:$|[^a-z])", low)
    if m_other:
        code = m_other.group(1).upper()
        return "TWD" if code == "NTD" else code
    if re.search(r"(?:^|[^a-z])s\$", low):
        return "SGD"
    if re.search(r"(?:^|[^a-z])nt\$", low):
        return "TWD"
    # Chinese RMB-denominated scale nouns (after checking 美元/港元/欧元/英镑/日元 above)
    if any(tok in head for tok in ("千亿元", "百亿元", "十亿元", "亿元", "億元", "千万元", "百万元", "百萬元", "十万元", "万元", "萬元", "千元")):
        return "CNY"
    if re.search(r"\bin\s+dollars(?:\s+per\s+share)?\b", low):
        return "USD"
    return None


def _parse_unit_scale_from_text(text: str) -> tuple[int | float | None, int | float | None, bool]:
    """Parse ``(money_scale, share_scale_override, shares_excepted)`` from table title/header text.

    Matches Chinese scale terms longest-first (``千亿``/``百亿``/``十亿``/``亿``/``千万``/``百万``/
    ``十万``/``万``/``千``) and explicit English unit declarations (never matching narrative
    quantities such as ``$466 million`` or ``31 million shares``).
    """
    raw = _clean_ws(_unescape_md(text))
    if not raw:
        return None, None, False
    low = raw.lower()

    # Check whether the header explicitly excepts share amounts/data from the table's monetary unit
    shares_excepted = False
    share_scale: int | float | None = None

    except_pat = r"(?:[,;(（]\s*|\b(?:billions?|millions?|thousands?|dollars?|yuan|rmb|usd)\s+)\bexcept\b([^)）;]*)"
    m_except = re.search(except_pat, low)
    exc_clause = m_except.group(1) if m_except else ""
    if exc_clause:
        # Any share or per-share exception requires explicit share scale for share rows
        if re.search(r"\b(?:shares?|ads|per[\s-]+(?:share|ads|unit))\b", exc_clause):
            shares_excepted = True

    cn_except_pat = r"[，,;；(（]?\s*除(?:每股|百分比|股数|股份)[^)）;；]*"
    m_cn_except = re.search(cn_except_pat, raw)
    if m_cn_except and any(tok in m_cn_except.group(0) for tok in ("股数", "股份", "每股")):
        shares_excepted = True

    if exc_clause:
        m_share_exc = re.search(
            r"(?:share(?:s|\s+amounts|\s+data)?|股数|股份)[^;)）]{0,60}?\b(?:in\s+)?(billions?|millions?|thousands?)\b",
            exc_clause,
        )
        if m_share_exc:
            share_scale = _scale_word_to_number(m_share_exc.group(1))
    if share_scale is None:
        m_share_direct = re.search(r"\bshares?\s+in\s+(billions?|millions?|thousands?)\b", low)
        if m_share_direct:
            share_scale = _scale_word_to_number(m_share_direct.group(1))
    if share_scale is None:
        m_share_paren = re.search(r"\(\s*(billions?|millions?|thousands?)\s+shares?\s*\)", low)
        if m_share_paren:
            share_scale = _scale_word_to_number(m_share_paren.group(1))
    if share_scale is None:
        m_share_cn = re.search(r"(?:股数|股份)[^，,；;)）]{0,15}?(亿股|千万股|百万股|十万股|万股|千股)", raw)
        if m_share_cn:
            share_scale = {
                "亿股": 100_000_000,
                "千万股": 10_000_000,
                "百万股": 1_000_000,
                "十万股": 100_000,
                "万股": 10_000,
                "千股": 1_000,
            }[m_share_cn.group(1)]

    # Strip unit "except ..." clauses before determining primary monetary scale (without eating a title starting with "Except")
    main_part = re.sub(except_pat, " ", low)
    main_part = re.sub(cn_except_pat, " ", main_part)
    main_raw = re.sub(except_pat, " ", raw, flags=re.IGNORECASE)
    main_raw = re.sub(cn_except_pat, " ", main_raw)

    # Longest-first Chinese unit scale matching
    cn_scales: tuple[tuple[tuple[str, ...], int], ...] = (
        (("千亿元", "千億元", "千亿", "千億"), 100_000_000_000),
        (("百亿元", "百億元", "百亿", "百億"), 10_000_000_000),
        (("十亿元", "十億元", "十亿", "十億"), 1_000_000_000),
        (("亿元", "億元", "亿美元", "亿港元", "亿港币", "人民币亿", "人民币：亿", "单位：亿", "單位：億"), 100_000_000),
        (("千万元", "千萬元", "千万", "千萬"), 10_000_000),
        (("百万元", "百萬元", "百万", "百萬"), 1_000_000),
        (("十万元", "十萬元", "十万", "十萬"), 100_000),
        (("万元", "萬元", "人民币万", "单位：万", "單位：萬"), 10_000),
        (("千元", "人民币千", "人民幣千", "单位：千", "單位：千"), 1_000),
        (("人民币元", "人民幣元", "单位：元", "單位：元"), 1),
    )
    for toks, scale_val in cn_scales:
        if any(tok in main_raw for tok in toks):
            return scale_val, share_scale, shares_excepted

    # Explicit English unit declarations (reject narrative quantities like "$466 million" or "31 million")
    m_en = re.search(
        r"(?:\bin\s+(?:(?:u\.s\.\s*|us\s*|hong\s+kong\s*|rmb\s*|cny\s*|usd\s*|hkd\s*|eur\s*|gbp\s*|dollars?\s+in\s+)?)"
        r"|\b(?:rmb|cny|usd|hkd|eur|gbp|us\$|hk\$|\$)\s*(?:,\s*)?(?:in\s+)?)"
        r"(billions?|millions?|thousands?)\b",
        main_part,
    )
    if m_en:
        return _scale_word_to_number(m_en.group(1)), share_scale, shares_excepted

    if re.search(r"(?:^|[^a-z0-9])(?:'000|000s)(?:$|[^a-z0-9])", main_part):
        return 1_000, share_scale, shares_excepted
    if re.search(r"\b(?:rmb|cny|usd|hkd|eur|gbp)\s*(?:bn|b)\b", main_part):
        return 1_000_000_000, share_scale, shares_excepted
    if re.search(r"\b(?:rmb|cny|usd|hkd|eur|gbp)\s*(?:mn|mm)\b", main_part):
        return 1_000_000, share_scale, shares_excepted
    if re.search(r"\b(?:rmb|cny|usd|hkd|eur|gbp)\s*k\b", main_part):
        return 1_000, share_scale, shares_excepted
    if re.search(r"\(\s*(billions?|millions?|thousands?)\s*\)", main_part):
        m_p = re.search(r"\(\s*(billions?|millions?|thousands?)\s*\)", main_part)
        assert m_p is not None
        return _scale_word_to_number(m_p.group(1)), share_scale, shares_excepted
    if re.search(r"\bin\s+(?:whole\s+)?(?:u\.s\.\s+)?(?:dollars|yuan|renminbi)\b", main_part):
        return 1, share_scale, shares_excepted

    return None, share_scale, shares_excepted


def _parse_row_share_scale(text: str) -> int | None:
    """Parse an explicit share unit scale from a share row or section label (e.g. ``(million shares)``)."""
    raw = _clean_ws(_unescape_md(text))
    low = raw.lower()
    if re.search(r"\(\s*(?:in\s+)?billions?(?:\s+of)?(?:\s+shares?)?\s*\)|\bbillion\s+shares?\b", low):
        return 1_000_000_000
    if re.search(r"\(\s*(?:in\s+)?millions?(?:\s+of)?(?:\s+shares?)?\s*\)|\bmillion\s+shares?\b", low):
        return 1_000_000
    if re.search(r"\(\s*(?:in\s+)?thousands?(?:\s+of)?(?:\s+shares?)?\s*\)|\bthousand\s+shares?\b", low):
        return 1_000
    if re.search(r"\(\s*in\s+shares\s*\)", low):
        return 1
    for tok, scale in (("亿股", 100_000_000), ("千万股", 10_000_000), ("百万股", 1_000_000), ("十万股", 100_000), ("万股", 10_000), ("千股", 1_000)):
        if tok in raw:
            return scale
    return None


def _scale_word_to_number(word: str) -> int | None:
    w = word.strip().lower()
    if w.startswith("billion"):
        return 1_000_000_000
    if w.startswith("million"):
        return 1_000_000
    if w.startswith("thousand"):
        return 1_000
    return None


def _normalize_xbrl_concept(raw: str) -> str:
    """Normalize ``us-gaap_Revenues`` -> ``us-gaap:Revenues`` when needed."""
    s = str(raw or "").strip()
    if not s or ":" in s:
        return s
    m = re.match(r"^([a-z0-9-]+)_([A-Za-z0-9_]+)$", s)
    if m:
        return f"{m.group(1)}:{m.group(2)}"
    return s


def _classify_xbrl_value_kind(concept: str, label: str, unit: str | None = None) -> tuple[str, str | None]:
    """Return ``(value_kind, currency_or_none)`` for an XBRL fact."""
    u = str(unit or "").strip()
    if u:
        if "/" in u:
            num_part, den_part = u.split("/", 1)
            if "share" in den_part.lower() or "ads" in den_part.lower():
                return "per_share", _normalize_currency(num_part)
        if u.lower() == "shares":
            return "shares", None
        if u.lower() in ("pure", "%", "percent"):
            low_cl = f"{concept} {label}".lower()
            if u == "%" or any(k in low_cl for k in ("percent", "rate", "ratio", "margin", "yield")):
                return "percent", None
            return "count", None
        ccy = _normalize_currency(u)
        if ccy:
            return "money", ccy

    c_low = concept.lower()
    l_low = label.lower()
    if (
        any(
            k in c_low
            for k in (
                "numberofshares",
                "weightedaveragenumberof",
                "sharesoutstanding",
                "sharesissued",
                "sharesauthorized",
                "commonstockshares",
            )
        )
        or "(in shares)" in l_low
        or "in thousands of shares" in l_low
    ):
        return "shares", None
    if (
        any(k in c_low for k in ("pershare", "perads", "peramericandepositaryshare", "perunit"))
        or (any(k in l_low for k in ("per share", "per ads", "per depositary", "每股", "每ads")) and "par value" not in l_low)
    ):
        ccy = _normalize_currency(label)
        return "per_share", ccy
    if any(k in c_low for k in ("percentage", "effectiveincometaxrate")) and not any(
        k in c_low for k in ("expense", "benefit", "liability", "asset", "amount")
    ):
        return "percent", None
    return "money", None


def _rel_workspace_path(path: Path, workspace_dir: Path) -> str:
    try:
        return path.resolve().relative_to(workspace_dir.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _load_json_file(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _clean_optional_str(val: Any) -> str | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, float) and math.isnan(val):
        return None
    s = _clean_ws(str(val))
    return s if s and s.lower() != "nan" else None


# ---------------------------------------------------------------------------
# Filings metadata index (from filings.json & _declared_sources)
# ---------------------------------------------------------------------------


def _build_filing_meta_index(
    filings_paths: list[Path],
    extra_sources: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}

    def _ingest_entry(entry: dict[str, Any]) -> None:
        accn = str(entry.get("accession_no") or "").strip()
        if not accn:
            doc_id = str(entry.get("document_id") or entry.get("identifier") or "")
            m = re.search(r"(\d{10}-\d{2}-\d{6})", doc_id)
            if m:
                accn = m.group(1)
        if not accn:
            return
        cur = index.setdefault(accn, {})
        for dst, src_keys in (
            ("form", ("form",)),
            ("filed", ("filing_date", "filed", "as_of")),
            ("report_date", ("report_date",)),
            ("url", ("url",)),
        ):
            if not cur.get(dst):
                for sk in src_keys:
                    val = entry.get(sk)
                    if val and str(val).strip():
                        cur[dst] = str(val).strip()[:10] if dst in ("filed", "report_date") else str(val).strip()
                        break

    for src in extra_sources:
        if isinstance(src, dict):
            _ingest_entry(src)

    for fp in filings_paths:
        if not fp.is_file():
            continue
        try:
            payload = _load_json_file(fp)
        except Exception:
            continue
        if isinstance(payload, dict):
            for key in ("data", "rows", "_declared_sources", "_sources"):
                items = payload.get(key)
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict):
                            _ingest_entry(item)
        elif isinstance(payload, list):
            for item in payload:
                if isinstance(item, dict):
                    _ingest_entry(item)

    return index


# ---------------------------------------------------------------------------
# Path A: company_facts.json parser
# ---------------------------------------------------------------------------


def _derived_quarter_start_date(frow: dict[str, Any], end_d: date, start_d: date) -> date:
    """Compute the true start date of a derived single quarter (next day after prior cumulative end)."""
    comps = frow.get("components")
    if isinstance(comps, list) and comps:
        prior_ends: list[date] = []
        for comp in comps:
            if not isinstance(comp, dict):
                continue
            ce = _parse_iso_date(comp.get("end"))
            if ce is not None and ce < end_d:
                prior_ends.append(ce)
        if prior_ends:
            return max(prior_ends) + timedelta(days=1)
    # Fallback when components are absent: if start_d is a month-end date (typical subtraction boundary), shift +1 day
    if start_d == _month_last_day(start_d.year, start_d.month):
        return start_d + timedelta(days=1)
    return start_d


def _extract_company_facts(
    path: Path,
    workspace_dir: Path,
    filing_index: dict[str, dict[str, Any]],
    sources_by_id: dict[str, dict[str, Any]],
    accession_currencies: dict[str, set[str]],
) -> tuple[list[dict[str, Any]], list[str], int | None]:
    """Extract facts from a normalized ``company_facts.json`` export."""
    warnings: list[str] = []
    facts: list[dict[str, Any]] = []
    rel_path = _rel_workspace_path(path, workspace_dir)

    try:
        raw = _load_json_file(path)
    except Exception as exc:
        return [], [f"{rel_path}: failed to read JSON ({exc})"], None

    if not isinstance(raw, dict):
        return [], [f"{rel_path}: expected JSON object"], None

    for key in ("_declared_sources", "_sources"):
        for item in raw.get(key) or []:
            if isinstance(item, dict):
                sub_idx = _build_filing_meta_index([], [item])
                for accn, meta in sub_idx.items():
                    filing_index.setdefault(accn, {}).update({k: v for k, v in meta.items() if v})

    node: dict[str, Any] = raw
    if "concepts" not in raw and isinstance(raw.get("data"), list) and raw["data"]:
        if isinstance(raw["data"][0], dict):
            node = raw["data"][0]
            for key in ("_declared_sources", "_sources"):
                for item in node.get(key) or []:
                    if isinstance(item, dict):
                        sub_idx = _build_filing_meta_index([], [item])
                        for accn, meta in sub_idx.items():
                            filing_index.setdefault(accn, {}).update({k: v for k, v in meta.items() if v})

    inferred_fye = node.get("fiscal_year_end_month")
    fye_out = int(inferred_fye) if isinstance(inferred_fye, int) and 1 <= inferred_fye <= 12 else None

    concepts = node.get("concepts")
    if not isinstance(concepts, dict):
        return [], [f"{rel_path}: missing 'concepts' mapping"], fye_out

    seen_keys: set[tuple[Any, ...]] = set()
    status_counts: dict[str, int] = {}

    for req_name in sorted(concepts.keys()):
        entry = concepts[req_name]
        if not isinstance(entry, dict):
            continue
        st = str(entry.get("status") or "")
        status_counts[st] = status_counts.get(st, 0) + 1
        if st != "ok":
            continue

        resolved_concept = _normalize_xbrl_concept(str(entry.get("resolved_concept") or req_name))
        label = _clean_ws(str(entry.get("label") or resolved_concept))
        fact_rows = entry.get("facts")
        if not isinstance(fact_rows, list) or not fact_rows:
            fact_rows = [entry]

        for frow in fact_rows:
            if not isinstance(frow, dict):
                continue
            val = _normalize_number(frow.get("val"))
            if val is None:
                continue

            end_iso = str(frow.get("end") or "").strip()[:10]
            end_d = _parse_iso_date(end_iso)
            if end_d is None:
                warnings.append(f"{rel_path}: skipped concept '{resolved_concept}' with invalid end date '{end_iso}'")
                continue

            derived = bool(frow.get("derived", entry.get("derived", False)))
            start_raw = frow.get("start")
            start_iso = str(start_raw).strip()[:10] if start_raw else None
            start_d = _parse_iso_date(start_iso) if start_iso else None

            if start_d is None:
                period_obj = _make_period_dict(period_type="instant", start=None, end=end_iso, span="instant")
            else:
                eff_start_d = _derived_quarter_start_date(frow, end_d, start_d) if derived else start_d
                days = (end_d - eff_start_d).days
                span = _span_from_days(days)
                if span is None:
                    warnings.append(
                        f"{rel_path}: skipped concept '{resolved_concept}' with unsupported duration ({eff_start_d.isoformat()}..{end_iso}, {days}d)"
                    )
                    continue
                period_obj = _make_period_dict(
                    period_type="duration",
                    start=eff_start_d.isoformat(),
                    end=end_iso,
                    span=span,
                )

            form = str(frow.get("form") or entry.get("form") or "").strip() or None
            filed = str(frow.get("filed") or entry.get("filed") or "").strip()[:10] or None
            accn = str(frow.get("accession_no") or entry.get("accession_no") or "").strip() or None
            concept_full = _normalize_xbrl_concept(str(frow.get("concept") or resolved_concept))
            # Each fact takes its own unit -> currency (never overwritten by another fact's currency)
            unit_str = str(frow.get("unit") or entry.get("unit") or "").strip()
            value_kind, currency = _classify_xbrl_value_kind(concept_full, label, unit_str)
            if unit_str and value_kind in ("money", "per_share") and currency is None:
                warnings.append(
                    f"{rel_path}: skipped concept '{concept_full}' due to unrecognized unit/currency '{unit_str}'"
                )
                continue

            if accn and currency and value_kind in ("money", "per_share"):
                accession_currencies.setdefault(accn, set()).add(currency)

            source_id = _register_xbrl_source(
                sources_by_id=sources_by_id,
                filing_index=filing_index,
                form=form,
                accession_no=accn,
                filed=filed,
                rel_path=rel_path,
                tag="company_facts",
            )

            restated = bool(
                frow.get("restated", frow.get("restated_in_later_filing", entry.get("restated", False)))
            )

            dedup_key = (
                source_id,
                concept_full,
                period_obj["type"],
                period_obj["start"],
                period_obj["end"],
                period_obj["span"],
                val,
                currency,
                derived,
                restated,
            )
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            statement = _infer_xbrl_statement(concept_full, period_obj["type"])
            fact_entry: dict[str, Any] = {
                "source_id": source_id,
                "concept": concept_full,
                "label": label,
                "statement": statement,
                "dimension": None,
                "period": period_obj,
                "value": val,
                "unit_scale": 1,
                "currency": currency,
                "value_kind": value_kind,
                "derived": derived,
                "restated": restated,
                "locator": {"table": None, "row": None, "col": None},
            }
            if derived:
                deriv_method = _clean_optional_str(
                    frow.get("derivation_method") or entry.get("derivation_method")
                )
                if deriv_method:
                    fact_entry["derivation_method"] = deriv_method
                raw_comps = (
                    frow.get("components")
                    if isinstance(frow.get("components"), list)
                    else (entry.get("components") if isinstance(entry.get("components"), list) else None)
                )
                if raw_comps:
                    norm_comps: list[dict[str, Any]] = []
                    for comp in raw_comps:
                        if not isinstance(comp, dict):
                            continue
                        c_val = _normalize_number(comp.get("val"))
                        if c_val is None:
                            continue
                        norm_comps.append(
                            {
                                "period": _clean_optional_str(comp.get("period")),
                                "val": c_val,
                                "start": _clean_optional_str(comp.get("start")),
                                "end": _clean_optional_str(comp.get("end")),
                                "form": _clean_optional_str(comp.get("form")),
                                "filed": _clean_optional_str(comp.get("filed")),
                                "accession_no": _clean_optional_str(comp.get("accession_no")),
                            }
                        )
                    if norm_comps:
                        fact_entry["components"] = norm_comps
            facts.append(fact_entry)

    if not facts:
        detail = ", ".join(f"{v} {k}" for k, v in sorted(status_counts.items())) or "empty"
        warnings.append(f"{rel_path}: 0 XBRL facts extracted ({detail})")

    return facts, warnings, fye_out


def _infer_xbrl_statement(concept: str, period_type: str) -> str:
    if period_type == "instant":
        return "balance"
    low = concept.lower()
    if any(k in low for k in ("cashprovided", "cashused", "cashflow", "paymentstoacquire", "proceedsfrom", "repayment")):
        return "cash"
    return "income"


def _register_xbrl_source(
    *,
    sources_by_id: dict[str, dict[str, Any]],
    filing_index: dict[str, dict[str, Any]],
    form: str | None,
    accession_no: str | None,
    filed: str | None,
    rel_path: str,
    tag: str,
) -> str:
    form_clean = (form or "XBRL").replace("/", "-")
    if accession_no:
        source_id = f"{form_clean}-{accession_no}"
    elif filed:
        source_id = f"{form_clean}-{filed}-{tag}"
    else:
        source_id = f"{form_clean}-{tag}"

    meta = filing_index.get(accession_no or "", {})
    if source_id not in sources_by_id:
        sources_by_id[source_id] = {
            "source_id": source_id,
            "kind": "xbrl",
            "form": form or meta.get("form"),
            "accession_no": accession_no,
            "filed": filed or meta.get("filed"),
            "url": meta.get("url"),
            "path": rel_path,
        }
    else:
        cur = sources_by_id[source_id]
        if not cur.get("url") and meta.get("url"):
            cur["url"] = meta["url"]
        if not cur.get("filed") and (filed or meta.get("filed")):
            cur["filed"] = filed or meta.get("filed")
    return source_id


# ---------------------------------------------------------------------------
# Path B: financials.json parser
# ---------------------------------------------------------------------------

_FIN_PERIOD_COL_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:\s*\(([^)]+)\))?$")

_BALANCE_SHEET_RE = re.compile(
    r"(?:balance\s+sheets?|financial\s+position|financial\s+condition|资产负债表|資產負債表|财务状况表|財務狀況表)",
    re.IGNORECASE,
)

_BEGINNING_YEAR_RE = re.compile(
    r"(?:\bbeginning\s+(?:balance\s+)?of\s+(?:the\s+)?(?:fiscal\s+)?year\b|"
    r"\b(?:balance(?:s)?|cash)\b[^,;()]{0,60}(?:,|at|\s)\s*beginning\s+of\s+(?:the\s+)?(?:fiscal\s+)?year\b|年初)",
    re.IGNORECASE,
)

_BEGINNING_PERIOD_RE = re.compile(
    r"(?:\bbeginning\s+of\s+(?:the\s+)?(?:period|quarter)\b|\bbeginning\s+balance\b|"
    r"\bbalance(?:s)?\s*(?:,|at)\s*beginning\b|"
    r"\bcash\b[^;()]{0,80}(?:,|—|–|-|\bat\b)\s*beginning\b|期初)",
    re.IGNORECASE,
)

_ENDING_BALANCE_RE = re.compile(
    r"(?:\bend\s+of\s+(?:the\s+)?(?:period|year|quarter|fiscal\s+year)\b|\bending\s+balance\b|"
    r"\bbalance(?:s)?\s*(?:,|at)\s*end\b|"
    r"\bcash\b[^;()]{0,80}(?:,|—|–|-|\bat\b)\s*end\b|期末|年末)",
    re.IGNORECASE,
)

_BALANCE_CHANGE_GUARD_RE = re.compile(
    r"(?:\b(?:increase|decrease|change|changes|growth|decline|variance|difference|delta|"
    r"net\s+change|compared\s+(?:to|with)|from|since|vs\.?|versus)\b[^,;()]{0,35}"
    r"\b(?:beginning|ending|end)(?:\s+of|\s+balance)\b|"
    r"(?:较|較|比|自|相比|与|與)[^，,。]{0,10}(?:期初|年初|期末|年末)|"
    r"(?:期初|年初|期末|年末)[^，,。]{0,6}(?:增加|减少|減少|增长|增長|下降|变动|變動|变化|變化|增减|增減)|"
    r"(?:增加|减少|減少|增长|增長|下降|变动|變動|变化|變化|增减|增減)[^，,。]{0,10}(?:期初|年初|期末|年末))",
    re.IGNORECASE,
)


def _classify_balance_boundary_row(label: str) -> str | None:
    """Classify opening/closing balance rows ('beginning_year', 'beginning_period', 'ending') while rejecting change/delta rows."""
    if not label or _BALANCE_CHANGE_GUARD_RE.search(label):
        return None
    if _BEGINNING_YEAR_RE.search(label):
        return "beginning_year"
    if _BEGINNING_PERIOD_RE.search(label):
        return "beginning_period"
    if _ENDING_BALANCE_RE.search(label):
        return "ending"
    return None


def _resolve_balance_boundary_period(
    period_obj: dict[str, Any],
    boundary: str,
    fye_month: int | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Convert a duration period to the exact opening/closing instant date for a balance-boundary row."""
    if period_obj.get("type") != "duration":
        return dict(period_obj), None
    if boundary == "ending":
        return _make_period_dict(period_type="instant", start=None, end=period_obj["end"], span="instant"), None
    if boundary == "beginning_period":
        if period_obj.get("start"):
            return _make_period_dict(period_type="instant", start=None, end=period_obj["start"], span="instant"), None
        return None, "missing period start date"
    if boundary == "beginning_year":
        if fye_month is not None:
            end_d = _parse_iso_date(period_obj["end"])
            if end_d is None:
                return None, "invalid period end date"
            _, eff_m = _effective_year_month(end_d)
            elapsed = (eff_m - fye_month - 1) % 12 + 1
            fy_start = _start_date_for_span(end_d, elapsed)
            return _make_period_dict(period_type="instant", start=None, end=fy_start.isoformat(), span="instant"), None
        if period_obj.get("span") == "12M" and period_obj.get("start"):
            return _make_period_dict(period_type="instant", start=None, end=period_obj["start"], span="instant"), None
        return None, "fiscal_year_end_month is required to resolve beginning-of-year instant date"
    return dict(period_obj), None


def _parse_financials_period_col(
    col_name: str,
    statement: str,
    fye_month: int | None,
    form: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Parse a ``financials.json`` period column -> ``(period_dict_or_none, reason_if_skipped)``."""
    m = _FIN_PERIOD_COL_RE.match(col_name.strip())
    if not m:
        return None, "unrecognized column format"
    end_iso = m.group(1)
    tag = (m.group(2) or "").strip().upper()
    end_d = _parse_iso_date(end_iso)
    if end_d is None:
        return None, "invalid ISO date"

    # Balance sheet columns are always instant point-in-time, even if tagged (Q3)/(FY)
    if statement == "balance":
        return _make_period_dict(period_type="instant", start=None, end=end_iso, span="instant"), None

    if tag in ("Q1", "Q2", "Q3", "Q4", "3M"):
        start_d = _start_date_for_span(end_d, 3)
        return _make_period_dict(period_type="duration", start=start_d.isoformat(), end=end_iso, span="3M"), None
    if tag in ("6M", "H1", "1H", "H2", "2H"):
        start_d = _start_date_for_span(end_d, 6)
        return _make_period_dict(period_type="duration", start=start_d.isoformat(), end=end_iso, span="6M"), None
    if tag == "9M":
        start_d = _start_date_for_span(end_d, 9)
        return _make_period_dict(period_type="duration", start=start_d.isoformat(), end=end_iso, span="9M"), None
    if tag in ("FY", "12M", "ANNUAL", "Y"):
        start_d = _start_date_for_span(end_d, 12)
        return _make_period_dict(period_type="duration", start=start_d.isoformat(), end=end_iso, span="12M"), None
    if tag == "YTD":
        if fye_month is None:
            return None, "cannot resolve (YTD) start date without fiscal_year_end_month"
        months = _ytd_months_for_end(end_d, fye_month)
        if months is None:
            return None, f"(YTD) end date {end_iso} does not align with fiscal_year_end_month={fye_month}"
        start_d = _start_date_for_span(end_d, months)
        return _make_period_dict(period_type="duration", start=start_d.isoformat(), end=end_iso, span=f"{months}M"), None
    if not tag and form and form.upper().startswith(("10-K", "20-F", "40-F")):
        if fye_month is None:
            return None, f"cannot infer annual period start for untagged {form} column without fiscal_year_end_month"
        _, eff_m = _effective_year_month(end_d)
        if eff_m != fye_month:
            return None, f"untagged {form} column {end_iso} does not match fiscal_year_end_month={fye_month}"
        start_d = _start_date_for_span(end_d, 12)
        return _make_period_dict(period_type="duration", start=start_d.isoformat(), end=end_iso, span="12M"), None
    return None, f"unrecognized period tag '{tag}'"


def _extract_financials(
    path: Path,
    workspace_dir: Path,
    fye_month: int | None,
    filing_index: dict[str, dict[str, Any]],
    sources_by_id: dict[str, dict[str, Any]],
    accession_currencies: dict[str, set[str]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Extract facts from a ``financials.json`` statement export."""
    warnings: list[str] = []
    facts: list[dict[str, Any]] = []
    rel_path = _rel_workspace_path(path, workspace_dir)

    try:
        raw = _load_json_file(path)
    except Exception as exc:
        return [], [f"{rel_path}: failed to read JSON ({exc})"]

    if not isinstance(raw, dict):
        return [], [f"{rel_path}: expected JSON object"]

    for key in ("_declared_sources", "_sources"):
        for item in raw.get(key) or []:
            if isinstance(item, dict):
                sub_idx = _build_filing_meta_index([], [item])
                for accn, meta in sub_idx.items():
                    filing_index.setdefault(accn, {}).update({k: v for k, v in meta.items() if v})

    rows = raw.get("rows")
    if not isinstance(rows, list):
        rows = raw.get("data") if isinstance(raw.get("data"), list) else []
    if not rows:
        return [], [f"{rel_path}: no filing rows in financials JSON"]

    for filing_idx, filing in enumerate(rows):
        if not isinstance(filing, dict):
            continue
        if filing.get("error") and not filing.get("statements"):
            warnings.append(f"{rel_path}: filing[{filing_idx}] error: {filing['error']}")
            continue

        form = _clean_optional_str(filing.get("form")) or _clean_optional_str(raw.get("form"))
        filed = _clean_optional_str(filing.get("filing_date"))
        accn = _clean_optional_str(filing.get("accession_no"))
        stmts = filing.get("statements")
        if not isinstance(stmts, dict):
            continue

        source_id = _register_xbrl_source(
            sources_by_id=sources_by_id,
            filing_index=filing_index,
            form=form,
            accession_no=accn,
            filed=filed[:10] if filed else None,
            rel_path=rel_path,
            tag="financials",
        )

        # Currency from matching accession in company_facts (only if unambiguous single currency) or explicit filing field
        raw_filing_ccy = _clean_optional_str(filing.get("currency") or raw.get("currency"))
        filing_ccy = _normalize_currency(raw_filing_ccy) if raw_filing_ccy else None
        if raw_filing_ccy and filing_ccy is None:
            warnings.append(
                f"{rel_path}: skipped filing {form or 'XBRL'} ({accn or filing_idx}) due to unrecognized currency '{raw_filing_ccy}'"
            )
            continue
        accn_ccys = accession_currencies.get(accn or "", set())
        if filing_ccy is None and len(accn_ccys) == 1:
            filing_ccy = next(iter(accn_ccys))
        elif filing_ccy is None and len(accn_ccys) > 1:
            warnings.append(
                f"{rel_path}: filing {form or 'XBRL'} ({accn}) has multiple currencies in company_facts ({', '.join(sorted(accn_ccys))}); currency left null"
            )

        for stmt_key in ("income", "balance", "cash"):
            records = stmts.get(stmt_key)
            if not isinstance(records, list) or not records:
                continue

            sample_keys: list[str] = []
            seen_col_names: set[str] = set()
            for rec in records:
                if isinstance(rec, dict):
                    for k in rec.keys():
                        if k not in seen_col_names:
                            seen_col_names.add(k)
                            sample_keys.append(k)

            period_cols: list[tuple[str, dict[str, Any]]] = []
            for col in sample_keys:
                if not re.match(r"^\d{4}-\d{2}-\d{2}", col):
                    continue
                p_obj, skip_reason = _parse_financials_period_col(col, stmt_key, fye_month, form)
                if p_obj is None:
                    warnings.append(
                        f"{rel_path}: skipped period column '{col}' in statement '{stmt_key}' ({skip_reason})"
                    )
                    continue
                period_cols.append((col, p_obj))

            if not period_cols:
                warnings.append(f"{rel_path}: statement '{stmt_key}' had no parseable period columns")
                continue

            stmt_facts: list[dict[str, Any]] = []
            stmt_aborted = False
            missing_ccy_rows = 0
            for row_idx, rec in enumerate(records):
                if not isinstance(rec, dict):
                    continue
                if bool(rec.get("abstract")):
                    continue

                concept = _normalize_xbrl_concept(_clean_optional_str(rec.get("concept")) or "")
                label = _clean_optional_str(rec.get("label")) or concept
                if not label:
                    continue

                is_dim = bool(rec.get("dimension"))
                dimension: str | None = None
                if is_dim:
                    dimension = (
                        _clean_optional_str(rec.get("dimension_label"))
                        or _clean_optional_str(rec.get("dimension_member_label"))
                        or _clean_optional_str(rec.get("dimension_member"))
                        or label
                    )

                row_unit = _clean_optional_str(rec.get("unit") or rec.get("currency"))
                value_kind, row_ccy = _classify_xbrl_value_kind(concept, label, unit=row_unit)
                currency: str | None = None
                if value_kind in ("money", "per_share"):
                    if row_unit:
                        # Explicit row unit/currency takes precedence; never overwrite with filing currency
                        if row_ccy is None:
                            warnings.append(
                                f"{rel_path}: skipped statement '{stmt_key}' ({form or 'XBRL'} {accn or ''}) due to unrecognized row unit/currency '{row_unit}' at row '{label}'".replace(" )", ")")
                            )
                            stmt_aborted = True
                            break
                        currency = row_ccy
                    else:
                        currency = row_ccy or filing_ccy
                        if currency is None:
                            missing_ccy_rows += 1

                boundary_kind = _classify_balance_boundary_row(label) if stmt_key == "cash" else None
                seen_fin_instant: set[tuple[Any, ...]] = set()

                for col_name, period_obj in period_cols:
                    val = _normalize_number(rec.get(col_name))
                    if val is None:
                        continue
                    eff_period = dict(period_obj)
                    if boundary_kind is not None:
                        resolved_p, b_err = _resolve_balance_boundary_period(eff_period, boundary_kind, fye_month)
                        if resolved_p is None:
                            warnings.append(
                                f"{rel_path}: skipped row '{label}' col '{col_name}' in statement '{stmt_key}' ({b_err})"
                            )
                            continue
                        eff_period = resolved_p
                        inst_key = (concept or label, dimension, eff_period["end"], currency, val)
                        if inst_key in seen_fin_instant:
                            continue
                        seen_fin_instant.add(inst_key)
                    stmt_facts.append(
                        {
                            "source_id": source_id,
                            "concept": concept or None,
                            "label": label,
                            "statement": stmt_key,
                            "dimension": dimension,
                            "period": eff_period,
                            "value": val,
                            "unit_scale": 1,
                            "currency": currency,
                            "value_kind": value_kind,
                            "derived": False,
                            "restated": False,
                            "locator": {"table": stmt_key, "row": row_idx, "col": col_name},
                        }
                    )

            if stmt_aborted:
                continue

            facts.extend(stmt_facts)
            if missing_ccy_rows > 0:
                warnings.append(
                    f"{rel_path}: statement '{stmt_key}' ({form or 'XBRL'} {accn or ''}) had {missing_ccy_rows} monetary/per-share row(s) without explicit currency metadata".replace(" )", ")")
                )

    return facts, warnings


# ---------------------------------------------------------------------------
# Path C: Structured Table Parsers (Markdown pipe tables & HTML <table> ONLY)
# ---------------------------------------------------------------------------

_COMPARISON_COL_RE = re.compile(
    r"(?:%\s*chang|yoy|y/y|qoq|q/q|constant\s+curren|%\s*of\s+rev|同比|环比|变动|變動|"
    r"^\s*(?:notes?|footnotes?|ref\.?|附注|注释|備註)\s*$)",
    re.IGNORECASE,
)

_EXPLICIT_COUNT_PRIORITY_RE = re.compile(
    r"(?:\b(?:number|count)\s+of\b|(?:人数|人數|数量|數量|户数|戶數|家数|家數|数|數)$)",
    re.IGNORECASE,
)

_OPERATING_COUNT_RE = re.compile(
    r"\b(?:number\s+of|count\s+of|users|customers|orders|trips|subscribers|members|buyers|employees|"
    r"headcount|active|consumers|deliveries|vehicles|stores|merchants|riders|drivers)\b|"
    r"用户|客户|订单|人数|活跃|会员|员工|门店|交付量|数量|户数|家数",
    re.IGNORECASE,
)

_PURE_MONETARY_TABLE_TITLE_RE = re.compile(
    r"\b(?:revenue|revenues|income|profit|loss|ebitda|ebita|cash\s+flows?|balance\s+sheets?|"
    r"expenses?|costs?|income\s+tax|aging\s+analysis|reconciliations?)\b|"
    r"收入|利润|现金流|资产负债|费用|成本",
    re.IGNORECASE,
)

_MIXED_KPI_TABLE_TITLE_RE = re.compile(
    r"\b(?:highlights?|summary|operating|operational|metrics?|kpi)\b|摘要|指标",
    re.IGNORECASE,
)

_MONETARY_LABEL_GUARD_RE = re.compile(
    r"\b(?:revenue|revenues|sales|income|profit|loss|cost|costs|expense|expenses|"
    r"ebitda|ebita|ebit|cash|bookings|gov|gmv|margin|fee|fees|tax|taxes|assets|liabilities|equity|"
    r"services?|deposits?|advances?|fund|funds|proceeds|stock|shares?|receivables?|payables?|"
    r"compensation|benefits?|value|spend|spending|billings?|price|prices|debt|notes?|loans?|"
    r"leases?|investments?|goodwill|intangibles?|capital|dividends?|interest|depreciation|"
    r"amortization|impairment|accrued|deferred|prepaid|unearned|provision|allowance|reserves?|"
    r"obligations?|payments?|purchases?|repurchases?|acquisitions?|balances?)\b|"
    r"收入|利润|成本|费用|費用|收费|收費|费率|費率|服务费|服務費|手续费|手續費|会员费|會員費|客户费|客戶費|管理费|管理費|"
    r"现金|毛利|资产|负债|存款|预收|应收|应付|薪酬|借款|投资|资本|股利|利息|折旧|摊销|服务|总额|金额|额|額|销售|銷售",
    re.IGNORECASE,
)

_PER_SHARE_ROW_RE = re.compile(
    r"(?:\b(?:eps|epads|per\s+share|per\s+ads|per\s+ordinary\s+share|per\s+common\s+share|"
    r"per\s+basic|per\s+diluted|earnings\s+per|net\s+income\s+per|net\s+loss\s+per)\b|"
    r"每股|每\s*ads)",
    re.IGNORECASE,
)

_WEIGHTED_AVG_RE = re.compile(r"\bweighted[\s-]*average\b|加权平均|加權平均", re.IGNORECASE)
_SHARES_SUBJECT_RE = re.compile(r"\b(?:ordinary\s+shares?|common\s+shares?|shares?|adss?)\b|股", re.IGNORECASE)

_SHARES_ROW_RE = re.compile(
    r"(?:\b(?:weighted[\s-]*average\s+(?:number\s+of\s+)?(?:(?:diluted|basic|ordinary|common)\s+)*shares?|"
    r"diluted\s+shares\s+outstanding|basic\s+shares\s+outstanding|"
    r"shares\s+used\s+(?:in\s+calculating|to\s+compute)|shares\s+outstanding|"
    r"shares\s*\(denominator\)|million\s+shares|thousand\s+shares)\b|"
    r"加权平均股数|普通股股数|稀释股数)",
    re.IGNORECASE,
)

_DASH_TOKEN_RE = re.compile(r"^(?:—|–|--|-|\*\*|n/?m|n/?a)(?:\s*%)?$", re.IGNORECASE)

# Standalone prefix tokens in split HTML/Markdown columns
_PREFIX_CELL_RE = re.compile(r"^(?:US\$|HK\$|\$|€|£|¥|\(|（)$", re.IGNORECASE)

# Standalone suffix / footnote tokens in split HTML/Markdown columns
_SUFFIX_OR_FOOTNOTE_CELL_RE = re.compile(
    r"^(?:\)|）|%|%\s*(?:\(\d+\))+|\)\s*%?(?:\(\d+\))*|）\s*%?(?:\(\d+\))*|(?:\(\d+\))+|\*+)$"
)

# Pure footnote-only cell (e.g. "(1)", "(2)(5)", "*") — used to recognize footnote-only columns
_PURE_FOOTNOTE_CELL_RE = re.compile(r"^(?:(?:\(\d+\))+|\*+)$")


def _classify_table_statement(title: str) -> str:
    low = title.lower()
    # Classify Non-GAAP / Adjusted / Reconciliation tables BEFORE formal statements
    # so titles like "Non-GAAP Statements of Operations" are never treated as GAAP income statements.
    if (
        re.search(r"(?:\bnon[\s-]*gaap\b|\badjusted\b|非公认会计准则|(?<!未)经调整|调整后)", low)
        or any(k in low for k in ("reconciliation", "adjusted ebitda", "free cash flow", "adjusted ebita"))
    ):
        return "non_gaap"
    if any(
        k in low
        for k in (
            "balance sheet",
            "financial position",
            "financial condition",
            "资产负债表",
            "資產負債表",
            "财务状况表",
            "財務狀況表",
        )
    ):
        return "balance"
    if any(
        k in low
        for k in (
            "statement of operations",
            "statements of operations",
            "income statement",
            "comprehensive income",
            "profit or loss",
            "利润表",
            "利潤表",
            "损益表",
        )
    ):
        return "income"
    if any(k in low for k in ("cash flow", "cash flows", "现金流量表", "現金流量表")):
        return "cash"
    if any(k in low for k in ("segment", "by offering", "by type", "breakdown", "equity method", "分部")):
        return "segment"
    if any(k in low for k in ("highlight", "summary", "key financial", "operating", "摘要")):
        return "operating"
    return "other"


def _parse_single_cell_value(
    raw_cell: str,
) -> tuple[str, int | float | None, bool, str | None]:
    """Parse one cell string -> ``(status, value, is_percent, cell_currency)``.

    ``status`` is one of: ``'ok'``, ``'empty'``, ``'truncated'``, ``'invalid'``.
    """
    s = _clean_ws(_unescape_md(raw_cell))
    if not s:
        return "empty", None, False, None

    # Strip trailing footnote annotations like "443 %(2)", "100(1)", or "(13)%(6)",
    # without stripping standalone parenthesized negative numbers like "(250)".
    if not s.startswith(("(", "（")):
        s_no_fn = re.sub(r"(?:\(\d+\))+$", "", s).strip() if re.search(r"(?:\(\d+\))+$", s) else s
    elif re.search(r"[)）]\s*%?\s*(?:\(\d+\))+$", s):
        s_no_fn = re.sub(r"(?:\(\d+\))+$", "", s).strip()
    else:
        s_no_fn = s

    if "\u2026" in s_no_fn or "..." in s_no_fn or re.search(r"[\[(<]\s*truncated\s*[\])>]", s_no_fn, re.IGNORECASE):
        if re.search(r"\d", s_no_fn):
            return "truncated", None, "%" in s_no_fn, None
        return "invalid", None, False, None

    if _DASH_TOKEN_RE.match(s_no_fn):
        return "empty", None, False, None

    cell_ccy = _normalize_currency(s_no_fn)
    has_bare_dollar = "$" in s_no_fn and cell_ccy is None

    # Strip known leading currency symbols (do NOT strip unknown prefixes like "C$" or "A$")
    cleaned = re.sub(
        r"^(?:US\$|HK\$|S\$|NT\$|RMB|CNY|USD|HKD|EUR|GBP|JPY|SGD|TWD|\$|€|£|¥)\s*",
        "",
        s_no_fn,
        flags=re.IGNORECASE,
    ).strip()
    if _DASH_TOKEN_RE.match(cleaned):
        return "empty", None, False, None

    is_percent = False
    if cleaned.endswith("%"):
        is_percent = True
        cleaned = cleaned[:-1].strip()

    is_neg = False
    if (cleaned.startswith("(") and cleaned.endswith(")")) or (cleaned.startswith("（") and cleaned.endswith("）")):
        is_neg = True
        cleaned = cleaned[1:-1].strip()
        if cleaned.endswith("%"):
            is_percent = True
            cleaned = cleaned[:-1].strip()
        inner_ccy = _normalize_currency(cleaned)
        if inner_ccy and not cell_ccy:
            cell_ccy = inner_ccy
        if "$" in cleaned and not cell_ccy:
            has_bare_dollar = True
        cleaned = re.sub(
            r"^(?:US\$|HK\$|S\$|NT\$|RMB|CNY|USD|HKD|EUR|GBP|JPY|\$|€|£|¥)\s*",
            "",
            cleaned,
            flags=re.IGNORECASE,
        ).strip()

    cleaned = cleaned.replace(",", "").replace("−", "-")
    if not re.fullmatch(r"[-+]?\d+(?:\.\d+)?", cleaned):
        return "invalid", None, False, None

    try:
        num = float(cleaned)
    except ValueError:
        return "invalid", None, False, None
    if is_neg:
        num = -abs(num)
    if num == 0.0:
        num = 0.0
    elif num.is_integer() and "." not in cleaned:
        num = int(num)

    ccy_marker = cell_ccy or ("$" if has_bare_dollar else None)
    return "ok", num, is_percent, ccy_marker


def _extract_span_keyword(text: str) -> str | None:
    """Extract duration span BEFORE instant cues so 'As of and for the three months' -> '3M'."""
    clean = _clean_ws(_unescape_md(text))
    low = clean.lower()

    # Check explicit YTD / parenthesized period-tag cues first
    if re.search(r"\(\s*ytd\s*\)|\b(?:ytd|year[\s-]+to[\s-]+date)\b", low) or any(
        tok in clean for tok in ("年初至今", "本年累计", "本年累計")
    ):
        return "YTD"
    if re.search(r"\(\s*(?:q[1-4]|3m)\s*\)", low):
        return "3M"
    if re.search(r"\(\s*(?:6m|h1|1h|h2|2h)\s*\)", low):
        return "6M"
    if re.search(r"\(\s*9m\s*\)", low):
        return "9M"
    if re.search(r"\(\s*(?:12m|fy|annual)\s*\)", low):
        return "12M"

    # Check duration spans before instant cues
    if re.search(r"\b(?:three|3)\s+months?\b", low):
        return "3M"
    if re.search(r"\b(?:six|6)\s+months?\b", low):
        return "6M"
    if re.search(r"\b(?:nine|9)\s+months?\b", low):
        return "9M"
    if re.search(r"\b(?:twelve|12)\s+months?\b", low):
        return "12M"
    if re.search(r"\b(?:(?:full\s+|fiscal\s+)?years?\s+ended|trailing\s+twelve)\b", low):
        return "12M"

    m_cn = re.search(r"止\s*(三|3|六|6|九|9|十二|12)\s*[个個]月", clean)
    if m_cn:
        return _CN_MONTH_SPAN_MAP.get(m_cn.group(1))
    if re.search(r"止年度|全年|年度$", clean):
        return "12M"

    # Instant cues only when NO duration phrase was found
    if re.search(r"\b(?:as\s+of|at)\b", low):
        return "instant"
    if re.search(r"^[于於]\s*\d{4}\s*年", clean):
        return "instant"
    return None


def _resolve_dated_period(
    end_d: date,
    *,
    span: str | None,
    statement: str,
    fye_month: int | None,
    cn_instant_cue: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    """Build a period dict from a parsed end date and span tag (balance sheet always forces instant)."""
    if statement == "balance":
        return _make_period_dict(period_type="instant", start=None, end=end_d.isoformat(), span="instant"), None
    eff_span = span
    if eff_span is None and cn_instant_cue:
        eff_span = "instant"
    if eff_span is None:
        return None, "missing span"
    if eff_span == "instant":
        return _make_period_dict(period_type="instant", start=None, end=end_d.isoformat(), span="instant"), None
    if eff_span == "YTD":
        if fye_month is None:
            return None, "fiscal_year_end_month is required to resolve YTD period"
        months = _ytd_months_for_end(end_d, fye_month)
        if months is None:
            return None, f"YTD end date {end_d.isoformat()} does not align with fiscal_year_end_month={fye_month}"
        start_d = _start_date_for_span(end_d, months)
        return _make_period_dict(period_type="duration", start=start_d.isoformat(), end=end_d.isoformat(), span=f"{months}M"), None
    months = _SPAN_TO_MONTHS.get(eff_span)
    if months is None:
        return None, f"unsupported span '{eff_span}'"
    start_d = _start_date_for_span(end_d, months)
    return _make_period_dict(period_type="duration", start=start_d.isoformat(), end=end_d.isoformat(), span=eff_span), None


def _parse_period_from_header_text(
    text: str,
    *,
    default_span: str | None = None,
    statement: str = "other",
    fye_month: int | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Parse ``(period_dict_or_none, failure_reason_or_none)`` from a column header string."""
    clean = _clean_ws(_unescape_md(text))
    if not clean:
        return None, "empty header"

    span = _extract_span_keyword(clean) or default_span

    # 1. Chinese date: 2026年9月30日
    m_cn_date = re.search(r"((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", clean)
    if m_cn_date:
        yr, mo, dy = int(m_cn_date.group(1)), int(m_cn_date.group(2)), int(m_cn_date.group(3))
        try:
            end_d = date(yr, mo, dy)
        except ValueError:
            return None, "invalid date"
        return _resolve_dated_period(
            end_d,
            span=span,
            statement=statement,
            fye_month=fye_month,
            cn_instant_cue=("于" in clean or "於" in clean),
        )

    # 2. ISO date: YYYY-MM-DD
    m_iso = re.search(r"\b((?:19|20)\d{2}-\d{2}-\d{2})\b", clean)
    if m_iso:
        end_d = _parse_iso_date(m_iso.group(1))
        if end_d is None:
            return None, "invalid ISO date"
        return _resolve_dated_period(end_d, span=span, statement=statement, fye_month=fye_month)

    # 3. English Month Day, Year (e.g. "September 30, 2026", "Sept. 30, 2025")
    m_en = re.search(r"\b([A-Za-z]{3,12}\.?)\s+(\d{1,2})\s*,?\s*((?:19|20)\d{2})\b", clean)
    if m_en:
        mo = _parse_month_token(m_en.group(1))
        dy = int(m_en.group(2))
        yr = int(m_en.group(3))
        if mo is None:
            return None, f"unrecognized month '{m_en.group(1)}'"
        try:
            end_d = date(yr, mo, dy)
        except ValueError:
            return None, "invalid date"
        return _resolve_dated_period(end_d, span=span, statement=statement, fye_month=fye_month)

    # 4. Fiscal-year-dependent shorthand periods (Q2 2026, 2Q26, FY2026Q2, 6M26, 9M26, H1 2026, FY2025)
    # Bare quarter labels (e.g. "Q2 2026") are ALWAYS interpreted by fiscal_year_end_month.
    # If fiscal_year_end_month is unknown (None), refuse to guess 12 and report reason.
    m_q = re.search(
        r"\b(?:([1-4])Q\s*(\d{2,4})|Q([1-4])\s*(?:FY)?(\d{2,4})|FY\s*(\d{2,4})\s*Q([1-4]))\b",
        clean,
        re.IGNORECASE,
    )
    if m_q:
        if fye_month is None:
            return None, f"fiscal_year_end_month is required to resolve fiscal quarter label '{m_q.group(0)}'"
        if m_q.group(1):
            q, yr_s = int(m_q.group(1)), m_q.group(2)
        elif m_q.group(3):
            q, yr_s = int(m_q.group(3)), m_q.group(4)
        else:
            yr_s, q = m_q.group(5), int(m_q.group(6))
        yr = int(yr_s) + 2000 if len(yr_s) == 2 else int(yr_s)
        end_total = (yr - 1) * 12 + (fye_month - 1) + q * 3
        end_d = _month_last_day(end_total // 12, end_total % 12 + 1)
        if statement == "balance":
            return _make_period_dict(period_type="instant", start=None, end=end_d.isoformat(), span="instant"), None
        start_d = _start_date_for_span(end_d, 3)
        return _make_period_dict(period_type="duration", start=start_d.isoformat(), end=end_d.isoformat(), span="3M"), None

    m_cum = re.search(r"\b(6M|9M|H1|1H)\s*(?:FY)?(\d{2,4})\b", clean, re.IGNORECASE)
    if m_cum:
        if fye_month is None:
            return None, f"fiscal_year_end_month is required to resolve cumulative label '{m_cum.group(0)}'"
        kind = m_cum.group(1).upper()
        yr_s = m_cum.group(2)
        yr = int(yr_s) + 2000 if len(yr_s) == 2 else int(yr_s)
        months = 9 if kind == "9M" else 6
        end_total = (yr - 1) * 12 + (fye_month - 1) + months
        end_d = _month_last_day(end_total // 12, end_total % 12 + 1)
        if statement == "balance":
            return _make_period_dict(period_type="instant", start=None, end=end_d.isoformat(), span="instant"), None
        start_d = _start_date_for_span(end_d, months)
        return _make_period_dict(period_type="duration", start=start_d.isoformat(), end=end_d.isoformat(), span=f"{months}M"), None

    m_fy = re.search(r"\bFY\s*(\d{2,4})\b", clean, re.IGNORECASE)
    if m_fy:
        if fye_month is None:
            return None, f"fiscal_year_end_month is required to resolve annual label '{m_fy.group(0)}'"
        yr_s = m_fy.group(1)
        yr = int(yr_s) + 2000 if len(yr_s) == 2 else int(yr_s)
        end_d = _month_last_day(yr, fye_month)
        if statement == "balance":
            return _make_period_dict(period_type="instant", start=None, end=end_d.isoformat(), span="instant"), None
        start_d = _start_date_for_span(end_d, 12)
        return _make_period_dict(period_type="duration", start=start_d.isoformat(), end=end_d.isoformat(), span="12M"), None

    return None, "unrecognized period header"


# ---------------------------------------------------------------------------
# Strict 2D Grid -> Facts Converter (shared by Markdown pipe & HTML tables)
# ---------------------------------------------------------------------------


def _normalize_table_columns(
    header_rows: list[list[str]],
    body_rows: list[list[str]],
    *,
    default_span: str | None = None,
    statement: str = "other",
    fye_month: int | None = None,
) -> tuple[list[str], list[list[str]]]:
    """Normalize split HTML/Markdown table columns into clean logical columns.

    Handles:
    - Spanning header propagation across consecutive empty header cells (including unit-only sub-header rows)
    - Strict header-checked merging of split prefix (``$`` | ``3,446``) and suffix/percent/paren/footnote columns
    - Distinguishing negative numbers like ``(1)`` in dated period columns (using ``default_span``) from footnotes
    - Dropping completely empty spacer columns
    """
    if not header_rows or not body_rows:
        return [], []

    ncols = max(max(len(r) for r in header_rows), max(len(r) for r in body_rows))
    h_grid = [r + [""] * (ncols - len(r)) for r in header_rows]
    b_grid = [r + [""] * (ncols - len(r)) for r in body_rows]

    # Step 1: Propagate spanning text rightward across empty cells in header rows:
    # (a) upper rows carrying period/comparison spans (e.g. "|  | Three Months Ended |  |  | ... |")
    # (b) unit-only spanning sub-header rows (e.g. "|  | (in millions, except per share data) |  |  | ... |")
    for r_idx in range(len(h_grid)):
        row = h_grid[r_idx]
        non_empty_vals = [row[c].strip() for c in range(1, ncols) if row[c].strip()]
        is_unit_only_row = bool(non_empty_vals) and all(
            _parse_unit_scale_from_text(v)[0] is not None
            and _parse_period_from_header_text(v, default_span=default_span, statement=statement, fye_month=fye_month)[0] is None
            and not re.search(r"\d", v)
            for v in non_empty_vals
        )
        if is_unit_only_row:
            cur_unit = ""
            for c_idx in range(1, ncols):
                cell = row[c_idx].strip()
                if cell:
                    cur_unit = cell
                elif cur_unit:
                    row[c_idx] = cur_unit
            continue

        if r_idx + 1 >= len(h_grid):
            continue
        cur_span = ""
        for c_idx in range(1, ncols):
            cell = row[c_idx].strip()
            if cell:
                if _extract_span_keyword(cell) is not None or _COMPARISON_COL_RE.search(cell):
                    cur_span = cell
                else:
                    cur_span = ""
            elif cur_span:
                row[c_idx] = cur_span

    # Build per-column structured representation (cols 1..ncols-1; col 0 is the row label column)
    cols: list[dict[str, Any]] = []
    for c_idx in range(1, ncols):
        hdr_parts = [h_grid[r][c_idx].strip() for r in range(len(h_grid))]
        body_vals = [b_grid[r][c_idx].strip() for r in range(len(b_grid))]
        cols.append({"hdr_parts": hdr_parts, "body": body_vals})

    def _hdr_text(col: dict[str, Any]) -> str:
        dedup: list[str] = []
        for p in col["hdr_parts"]:
            if p and (not dedup or dedup[-1] != p):
                dedup.append(p)
        return _clean_ws(" ".join(dedup))

    def _col_period(h_txt: str) -> dict[str, Any] | None:
        if not h_txt or _COMPARISON_COL_RE.search(h_txt):
            return None
        return _parse_period_from_header_text(
            h_txt,
            default_span=default_span,
            statement=statement,
            fye_month=fye_month,
        )[0]

    def _words_subset(small: str, big: str) -> bool:
        s_words = set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", _unescape_md(small).lower()))
        b_words = set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", _unescape_md(big).lower()))
        return bool(s_words) and s_words.issubset(b_words)

    def _is_empty_col(col: dict[str, Any]) -> bool:
        return all(v == "" for v in col["body"])

    def _is_prefix_col(col: dict[str, Any]) -> bool:
        non_empty = [v for v in col["body"] if v]
        return bool(non_empty) and all(bool(_PREFIX_CELL_RE.match(v)) for v in non_empty)

    def _is_suffix_col(col: dict[str, Any], prev_col: dict[str, Any] | None = None) -> bool:
        non_empty = [v for v in col["body"] if v]
        if not non_empty:
            return False
        if not all(bool(_SUFFIX_OR_FOOTNOTE_CELL_RE.match(v)) for v in non_empty):
            return False
        # Pure "(1)"/"(2)" cells inside a column whose header resolves to a reporting period
        # (including via left-corner default_span) are negative numbers (-1, -2), NOT footnotes,
        # UNLESS it is a repeated-header footnote sub-column sitting directly next to populated cells in prev_col.
        if all(bool(_PURE_FOOTNOTE_CELL_RE.match(v)) for v in non_empty):
            if _col_period(_hdr_text(col)) is not None:
                if prev_col is None or not _headers_compatible_for_merge(prev_col, col, role="suffix"):
                    return False
                if not all(bool(a) for a, b in zip(prev_col["body"], col["body"]) if b):
                    return False
        return True

    def _cells_complementary(left_body: list[str], right_body: list[str]) -> bool:
        """True if merging left_body and right_body never combines two independent numeric values."""
        for a, b in zip(left_body, right_body):
            if not a or not b:
                continue
            if _PREFIX_CELL_RE.match(a):
                continue
            if _SUFFIX_OR_FOOTNOTE_CELL_RE.match(b):
                continue
            return False
        return True

    def _merge_cell_pair(a: str, b: str, *, right_is_pure_footnote: bool = False) -> str:
        if right_is_pure_footnote and _PURE_FOOTNOTE_CELL_RE.match(b):
            return a
        if not a:
            return b
        if not b:
            return a
        if _PREFIX_CELL_RE.match(a):
            return f"{a}{b}"
        if _SUFFIX_OR_FOOTNOTE_CELL_RE.match(b):
            return f"{a}{b}"
        return f"{a} {b}"

    def _merge_hdr_parts(a_parts: list[str], b_parts: list[str]) -> list[str]:
        out: list[str] = []
        for ap, bp in zip(a_parts, b_parts):
            if not ap:
                out.append(bp)
            elif not bp or ap == bp:
                out.append(ap)
            elif bp in ap:
                out.append(ap)
            elif ap in bp:
                out.append(bp)
            else:
                out.append(f"{ap} {bp}")
        return out

    def _headers_compatible_for_merge(left_col: dict[str, Any], right_col: dict[str, Any], *, role: str) -> bool:
        lh = _hdr_text(left_col)
        rh = _hdr_text(right_col)
        lp = _col_period(lh)
        rp = _col_period(rh)
        lc = _normalize_currency(lh)
        rc = _normalize_currency(rh)
        lu = _parse_unit_scale_from_text(lh)[0]
        ru = _parse_unit_scale_from_text(rh)[0]

        # Hard conflict checks: never merge across distinct periods, currencies, units, or comparison vs period
        if lp is not None and rp is not None and lp != rp:
            return False
        if lc is not None and rc is not None and lc != rc:
            return False
        if lu is not None and ru is not None and lu != ru:
            return False
        l_comp = bool(_COMPARISON_COL_RE.search(lh))
        r_comp = bool(_COMPARISON_COL_RE.search(rh))
        if l_comp and rp is not None:
            return False
        if r_comp and lp is not None:
            return False

        if lh == rh:
            return True

        if role == "prefix":
            if not lh:
                return True
            if lp is None and _words_subset(lh, rh):
                return True
            if rp is None and (not rh or _words_subset(rh, lh)):
                return True
            if lp is not None and rp == lp and (_words_subset(lh, rh) or _words_subset(rh, lh)):
                return True
            return False

        if role == "suffix":
            if not rh:
                return True
            if rp is None and _words_subset(rh, lh):
                return True
            if lp is not None and rp == lp and _words_subset(rh, lh):
                return True
            if l_comp and r_comp:
                return True
            return False

        # role == "complementary"
        if not rh:
            return True
        if rp is None and _words_subset(rh, lh):
            return True
        if lp is not None and rp == lp and (_words_subset(rh, lh) or _words_subset(lh, rh)):
            return True
        if _is_empty_col(left_col) and left_col["hdr_parts"][0] and left_col["hdr_parts"][0] == right_col["hdr_parts"][0]:
            return True
        return False

    # Iterative merge pass
    changed = True
    while changed and len(cols) > 1:
        changed = False
        new_cols: list[dict[str, Any]] = []
        i = 0
        while i < len(cols):
            cur = cols[i]
            # 1. Standalone prefix column (e.g. '$' only) merges into next column ONLY if headers match/compatible
            if (
                _is_prefix_col(cur)
                and i + 1 < len(cols)
                and _headers_compatible_for_merge(cur, cols[i + 1], role="prefix")
                and _cells_complementary(cur["body"], cols[i + 1]["body"])
            ):
                nxt = cols[i + 1]
                new_cols.append(
                    {
                        "hdr_parts": _merge_hdr_parts(cur["hdr_parts"], nxt["hdr_parts"]),
                        "body": [_merge_cell_pair(a, b) for a, b in zip(cur["body"], nxt["body"])],
                    }
                )
                i += 2
                changed = True
                continue

            # 2. Standalone suffix / percent / footnote column merges into previous column ONLY if headers match/compatible
            if new_cols and _is_suffix_col(cur, prev_col=new_cols[-1]):
                prev = new_cols[-1]
                if (
                    _headers_compatible_for_merge(prev, cur, role="suffix")
                    and _cells_complementary(prev["body"], cur["body"])
                ):
                    cur_non_empty = [v for v in cur["body"] if v]
                    is_fn_only = bool(cur_non_empty) and all(bool(_PURE_FOOTNOTE_CELL_RE.match(v)) for v in cur_non_empty)
                    prev["body"] = [
                        _merge_cell_pair(a, b, right_is_pure_footnote=is_fn_only)
                        for a, b in zip(prev["body"], cur["body"])
                    ]
                    # Do not pollute prev's header with partial suffix-column text unless prev lacks header
                    if not _hdr_text(prev):
                        prev["hdr_parts"] = cur["hdr_parts"]
                    i += 1
                    changed = True
                    continue

            # 3. Complementary adjacent columns with compatible headers (e.g. merged-cell header repeated over '$' & value)
            if (
                i + 1 < len(cols)
                and _headers_compatible_for_merge(cur, cols[i + 1], role="complementary")
                and _cells_complementary(cur["body"], cols[i + 1]["body"])
            ):
                nxt = cols[i + 1]
                nxt_non_empty = [v for v in nxt["body"] if v]
                nxt_fn_only = (
                    bool(nxt_non_empty)
                    and all(bool(_PURE_FOOTNOTE_CELL_RE.match(v)) for v in nxt_non_empty)
                    and _col_period(_hdr_text(nxt)) is None
                )
                # Do not merge a distinct pure-(n) data column carrying a period header into cur
                if (
                    bool(nxt_non_empty)
                    and all(bool(_PURE_FOOTNOTE_CELL_RE.match(v)) for v in nxt_non_empty)
                    and _col_period(_hdr_text(nxt)) is not None
                ):
                    new_cols.append(cur)
                    i += 1
                    continue
                new_cols.append(
                    {
                        "hdr_parts": _merge_hdr_parts(cur["hdr_parts"], nxt["hdr_parts"]),
                        "body": [
                            _merge_cell_pair(a, b, right_is_pure_footnote=nxt_fn_only)
                            for a, b in zip(cur["body"], nxt["body"])
                        ],
                    }
                )
                i += 2
                changed = True
                continue

            new_cols.append(cur)
            i += 1
        cols = new_cols

    # Drop remaining completely-empty spacer columns (e.g. trailing empty column at right edge of table)
    cols = [c for c in cols if not _is_empty_col(c)]

    final_headers = [_hdr_text(c) for c in cols]
    num_rows = len(b_grid)
    final_body = [[b_grid[r][0].strip()] + [c["body"][r] for c in cols] for r in range(num_rows)]
    return final_headers, final_body


def _is_subheader_row(row: list[str]) -> bool:
    """True if a row immediately following the Markdown separator is a sub-header row (dates/currencies/units)."""
    val_cells = [c.strip() for c in row[1:] if c.strip()]
    lbl = row[0].strip()
    if not val_cells:
        # Only a sub-header if col 0 itself is a unit declaration like "(in millions)"
        if lbl and _parse_unit_scale_from_text(lbl)[0] is not None and lbl.startswith(("(", "（")):
            return True
        return False

    # Check if every non-empty value cell is a date/period/year/currency/unit/comparison header (not a data amount)
    for vc in val_cells:
        clean = _clean_ws(_unescape_md(vc))
        if re.fullmatch(r"(?:19|20)\d{2}", clean):
            continue
        if _normalize_currency(clean) is not None and not re.search(r"\d", clean):
            continue
        if _COMPARISON_COL_RE.search(clean):
            continue
        if _extract_span_keyword(clean) is not None:
            continue
        if _parse_unit_scale_from_text(clean)[0] is not None and not re.search(r"\d", clean):
            continue
        if re.search(r"\b[A-Za-z]{3,12}\.?\s+\d{1,2}\s*,?\s*(?:19|20)\d{2}\b", clean):
            continue
        if re.search(r"(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", clean):
            continue
        if re.fullmatch(r"\(?(?:in\s+millions|in\s+thousands|in\s+billions)[^)]*\)?", clean, re.IGNORECASE):
            continue
        return False
    return True


def _is_layout_or_footnote_table(grid: list[list[str]]) -> bool:
    """Return True for non-financial layout blocks (single-column boxes, bullet lists, footnote lists)."""
    if not grid or len(grid[0]) < 2:
        return True
    non_empty_rows = [r for r in grid if any(c.strip() for c in r)]
    if not non_empty_rows:
        return True
    # 2-column bullet/footnote list: col 0 is "(1)", "(2)", "·", "•", "(i)", "(ii)" and col 1 is prose
    if len(grid[0]) == 2:
        col0_vals = [r[0].strip() for r in non_empty_rows if r[0].strip()]
        if col0_vals and all(re.fullmatch(r"(?:\(\d+\)|\([ivx]+\)|·|•|\*+)", v, re.IGNORECASE) for v in col0_vals):
            return True
    return False


def _filter_caption_lines_for_units(context_lines: list[str]) -> list[str]:
    """Keep ONLY the immediate table title and its unit/unaudited subtitles; never cross an earlier section heading."""
    eligible: list[str] = []
    for raw in reversed(context_lines):
        ln = _clean_ws(raw)
        if not ln:
            continue
        # Stop at bullet points, footnotes, or previous table rows
        if ln.startswith(("•", "·", "◦", "- ", "* ", "|")):
            break
        if re.match(r"^(?:\\)?\(\d+\)", ln):
            break
        unesc = _unescape_md(ln)
        is_heading = ln.startswith("#") or (ln.startswith("**") and ln.endswith("**"))
        stripped = unesc.lstrip("#").strip().strip("*").strip()
        is_paren_qualifier = stripped.startswith(("(", "（")) and stripped.endswith((")", "）"))
        is_cn_unit_line = bool(re.match(r"^(?:单位|單位|币种|幣種|unit|currency)\s*[:：]", stripped, re.IGNORECASE))
        is_unaudited = stripped.lower() == "unaudited"
        # Reject narrative sentences (ending with '.'/'。' and not a heading/unit subtitle)
        if not (is_heading or is_paren_qualifier or is_cn_unit_line or is_unaudited):
            if stripped.endswith((".", "。")) or len(stripped) > 160:
                break
        eligible.append(stripped)
        # Once we reach the table's own real title (not just a unit/unaudited qualifier), stop so we never
        # cross upward into a preceding section heading.
        if not (is_paren_qualifier or is_cn_unit_line or is_unaudited):
            break
        if len(eligible) >= 4:
            break
    eligible.reverse()
    return eligible


def _parse_grid_table(
    *,
    header_rows: list[list[str]],
    body_rows: list[list[str]],
    context_lines: list[str],
    source_id: str,
    table_idx: int,
    fye_month: int | None,
    doc_dollar_families: set[str],
    rel_path: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse one normalized Markdown or HTML table grid into facts (strict: all-or-nothing per table)."""
    if not header_rows or not body_rows:
        return [], []

    caption_lines = _filter_caption_lines_for_units(context_lines)
    title = next(
        (ln for ln in reversed(caption_lines) if ln and not ln.startswith(("(", "（")) and ln.lower() != "unaudited"),
        f"table_{table_idx}",
    )

    # Extract table-level unit/currency ONLY from immediate table title/subtitle and top-left corner cell
    header_flat = " ".join(c.strip() for r in header_rows for c in r if c.strip())
    caption_flat = " ".join(caption_lines)
    header_corner_flat = " ".join(r[0].strip() for r in header_rows if r and r[0].strip())
    table_scope_text = f"{caption_flat} {header_corner_flat}".strip()
    statement = _classify_table_statement(f"{caption_flat} {header_flat}")

    # Reject tables declaring an unknown currency in their title/header (e.g. "Canadian dollars", "MX$")
    unknown_ccy = _detect_unknown_currency_phrase(f"{caption_flat} {header_flat}")
    if unknown_ccy is not None:
        return [], [f"{rel_path} [{title}]: skipped table due to unrecognized currency '{unknown_ccy}'"]

    table_money_scale, table_share_scale, table_shares_excepted = _parse_unit_scale_from_text(table_scope_text)
    table_ccy = _normalize_currency(table_scope_text)
    left_span_hint = _extract_span_keyword(header_corner_flat)

    # Normalize split sub-columns (passing left_span_hint/statement/fye_month for strict header & footnote checks)
    col_headers, norm_body = _normalize_table_columns(
        header_rows,
        body_rows,
        default_span=left_span_hint,
        statement=statement,
        fye_month=fye_month,
    )
    if not col_headers or not norm_body:
        return [], []

    # Check if there are any actual data cells in the body (ignore pure layout/heading tables)
    if not any(any(c.strip() for c in r[1:]) for r in norm_body):
        return [], []

    # Build column specs with per-column unit & currency (column header overrides table title when both exist)
    col_specs: list[dict[str, Any]] = []
    period_errors: list[str] = []
    for idx, hdr in enumerate(col_headers):
        is_comp = bool(_COMPARISON_COL_RE.search(hdr))
        unk_col_ccy = _detect_unknown_currency_phrase(hdr)
        if not is_comp and unk_col_ccy is not None:
            return [], [f"{rel_path} [{title}]: skipped table due to unrecognized column currency '{unk_col_ccy}'"]
        col_ccy = _normalize_currency(hdr)
        col_money_scale, col_share_scale, col_shares_excepted = _parse_unit_scale_from_text(hdr)
        eff_money_scale = col_money_scale if col_money_scale is not None else table_money_scale
        eff_share_scale = col_share_scale if col_share_scale is not None else table_share_scale
        eff_shares_excepted = col_shares_excepted or table_shares_excepted

        if is_comp:
            period, err = None, None
        else:
            period, err = _parse_period_from_header_text(
                hdr,
                default_span=left_span_hint,
                statement=statement,
                fye_month=fye_month,
            )
            # Currency-only translation column immediately right of a dated column inherits period
            if period is None and col_ccy and col_specs and col_specs[-1].get("period") is not None:
                if not re.search(r"\d", hdr):
                    period, err = dict(col_specs[-1]["period"]), None
            if period is None and err:
                period_errors.append(f"'{hdr or f'col_{idx}'}' ({err})")
        col_specs.append(
            {
                "index": idx,
                "header": hdr or f"col_{idx}",
                "period": period,
                "currency": col_ccy,
                "money_scale": eff_money_scale,
                "share_scale": eff_share_scale,
                "shares_excepted": eff_shares_excepted,
                "is_comparison": is_comp,
            }
        )

    active_cols = [c for c in col_specs if not c["is_comparison"]]
    if not active_cols:
        return [], [f"{rel_path} [{title}]: skipped table with no reporting period columns"]

    if period_errors:
        return [], [f"{rel_path} [{title}]: skipped table due to unrecognized period column(s): {', '.join(period_errors)}"]

    # Unit inheritance: if table title has no unit and only some columns declare a unit,
    # inherit that unit into the remaining columns whenever all declared column units agree.
    if table_money_scale is None:
        declared_scales = {c["money_scale"] for c in active_cols if c["money_scale"] is not None}
        if len(declared_scales) == 1 and any(c["money_scale"] is None for c in active_cols):
            shared_scale = next(iter(declared_scales))
            declared_share_scales = {c["share_scale"] for c in active_cols if c["share_scale"] is not None}
            shared_share_scale = next(iter(declared_share_scales)) if len(declared_share_scales) == 1 else None
            any_shares_excepted = any(c["shares_excepted"] for c in active_cols)
            for c in active_cols:
                if c["money_scale"] is None:
                    c["money_scale"] = shared_scale
                    if c["share_scale"] is None and shared_share_scale is not None:
                        c["share_scale"] = shared_share_scale
                    if any_shares_excepted:
                        c["shares_excepted"] = True

    # Currency inheritance / mixed column check:
    # If table title provides a currency, columns omitting currency inherit table_ccy;
    # only when table_ccy is absent and some columns declare a currency while others omit it -> skip table.
    if any(c.get("currency") is not None for c in active_cols) and any(c.get("currency") is None for c in active_cols):
        if table_ccy is not None:
            for c in active_cols:
                if c.get("currency") is None:
                    c["currency"] = table_ccy
        else:
            return [], [
                f"{rel_path} [{title}]: skipped table due to mixed currency headers (some period columns lack a recognizable currency)"
            ]

    # Deduplicate identical (period, currency) columns by comparing RAW normalized cell text (not numeric value).
    # Any cell text difference (including "100%" vs "100", "12x" vs "100", "" vs "100") or unit mismatch skips the whole table.
    dedup_cols: list[dict[str, Any]] = []
    sig_to_col_pos: dict[tuple[Any, ...], int] = {}
    for c in active_cols:
        p = c["period"]
        sig = (p["type"], p["start"], p["end"], p["span"], c.get("currency"))
        if sig not in sig_to_col_pos:
            sig_to_col_pos[sig] = len(dedup_cols)
            dedup_cols.append(c)
        else:
            existing = dedup_cols[sig_to_col_pos[sig]]
            if existing.get("money_scale") != c.get("money_scale"):
                return [], [
                    f"{rel_path} [{title}]: skipped table due to conflicting unit scales on duplicate period columns ({p['end']} {p['span']})"
                ]
            ex_idx = existing["index"]
            cur_idx = c["index"]
            for row in norm_body:
                v1 = _clean_ws(_unescape_md(row[ex_idx + 1] if ex_idx + 1 < len(row) else ""))
                v2 = _clean_ws(_unescape_md(row[cur_idx + 1] if cur_idx + 1 < len(row) else ""))
                if v1 != v2:
                    return [], [
                        f"{rel_path} [{title}]: skipped table due to conflicting duplicate period columns ({p['end']} {p['span']}: '{v1}' vs '{v2}')"
                    ]

    # Build logical data rows with section tracking (including implicit balance-sheet non-current transitions)
    data_rows: list[dict[str, Any]] = []
    cur_section = ""
    for row in norm_body:
        lbl = _clean_ws(_unescape_md(row[0]))
        val_cells = [row[c["index"] + 1] if c["index"] + 1 < len(row) else "" for c in dedup_cols]
        if not any(vc.strip() for vc in val_cells):
            if lbl:
                cur_section = lbl
            continue
        data_rows.append({"label": lbl, "section": cur_section, "cells": val_cells})
        lbl_low = lbl.lower()
        if re.fullmatch(r"total\s+current\s+assets|流动资产合计|流動資產合計", lbl_low):
            cur_section = "Non-current assets"
        elif re.fullmatch(r"total\s+current\s+liabilities|流动负债合计|流動負債合計", lbl_low):
            cur_section = "Non-current liabilities"

    return _emit_facts_from_parsed_table(
        source_id=source_id,
        table_title=title,
        statement=statement,
        active_cols=dedup_cols,
        data_rows=data_rows,
        table_currency=table_ccy,
        doc_dollar_families=doc_dollar_families,
        fye_month=fye_month,
        rel_path=rel_path,
    )


def _emit_facts_from_parsed_table(
    *,
    source_id: str,
    table_title: str,
    statement: str,
    active_cols: list[dict[str, Any]],
    data_rows: list[dict[str, Any]],
    table_currency: str | None,
    doc_dollar_families: set[str],
    fye_month: int | None,
    rel_path: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Fact emitter for one parsed table.

    Table-wide errors (unreadable cell, missing/ambiguous currency, missing/conflicting unit scale,
    ambiguous count-vs-money table) skip the entire table; row-local ambiguities (unscaled excepted
    share row, indistinguishable duplicate row labels, unresolvable beginning-of-year row) skip only
    those rows and record warnings while keeping the rest of the table.
    """
    facts: list[dict[str, Any]] = []
    row_warnings: list[str] = []

    # Pass 1: Parse and validate EVERY cell in EVERY active column across ALL data rows
    parsed_rows: list[tuple[dict[str, Any], list[tuple[dict[str, Any], tuple[str, int | float | None, bool, str | None]]]]] = []
    any_row_has_bare_dollar = False
    # US$ and bare '$' are the same USD; bare '$' is ambiguous only if another prefixed X$
    # (e.g. HK$, MX$, C$, A$, NT$, S$) or non-USD dollar currency appears in the document.
    bare_dollar_ambiguous = bool(doc_dollar_families - {"USD", "PREFIX:US$"})

    for row_idx, r in enumerate(data_rows):
        row_parsed: list[tuple[dict[str, Any], tuple[str, int | float | None, bool, str | None]]] = []
        row_has_dollar = False
        row_has_explicit_ccy = False
        for c_pos, c in enumerate(active_cols):
            raw_val = r["cells"][c_pos] if c_pos < len(r["cells"]) else ""
            parsed = _parse_single_cell_value(raw_val)
            status, _val, _is_pct, ccy_mark = parsed
            if status in ("invalid", "truncated"):
                return [], [
                    f"{rel_path} [{table_title}]: skipped table due to unreadable cell '{raw_val}' at row '{r['label'] or row_idx}', col '{c['header']}'"
                ]
            if ccy_mark == "$":
                row_has_dollar = True
                any_row_has_bare_dollar = True
            elif ccy_mark is not None:
                row_has_explicit_ccy = True
            row_parsed.append((c, parsed))
        parsed_rows.append(
            (dict(r, _row_has_dollar=row_has_dollar, _row_has_explicit_ccy=row_has_explicit_ccy), row_parsed)
        )

    if not parsed_rows:
        return [], []

    # Pass 1.5: Classify rows and resolve duplicate row labels across sections (all-or-nothing)
    table_is_pure_monetary_breakdown = (
        statement in ("income", "balance", "cash")
        or (
            bool(_PURE_MONETARY_TABLE_TITLE_RE.search(table_title))
            and not bool(_MIXED_KPI_TABLE_TITLE_RE.search(table_title))
        )
    )
    classified_rows: list[dict[str, Any]] = []
    for row_num, (r, row_parsed) in enumerate(parsed_rows):
        label = _clean_ws(r["label"])
        if not label:
            continue
        section = _clean_ws(r.get("section") or "")
        lbl_ctx = f"{section} {label}".strip()

        is_shares = bool(_SHARES_ROW_RE.search(lbl_ctx)) or (
            bool(_WEIGHTED_AVG_RE.search(lbl_ctx)) and bool(_SHARES_SUBJECT_RE.search(lbl_ctx))
        )
        # Strip "for computing / used in calculating ... per share" clauses so EPS numerator rows stay 'money'
        lbl_for_ps = re.sub(
            r"\b(?:for\s+computing|for\s+calculating|used\s+(?:in|to)\s+(?:calculating|compute))\b.*$",
            "",
            lbl_ctx,
            flags=re.IGNORECASE,
        ).strip()
        is_per_share = (
            (not is_shares)
            and (not section.lower().startswith("numerator"))
            and bool(_PER_SHARE_ROW_RE.search(lbl_for_ps))
        )
        label_core = re.sub(r"(?:\s*(?:\([^)]*\)|（[^）]*）|\*+))+$", "", label).strip()
        is_explicit_count = bool(_EXPLICIT_COUNT_PRIORITY_RE.search(label_core))
        has_count_word = (
            (not is_shares)
            and (not is_per_share)
            and (not table_is_pure_monetary_breakdown)
            and (not re.match(r"^(?:from|to|by)\s+", label, re.IGNORECASE))
            and (
                is_explicit_count
                or (bool(_OPERATING_COUNT_RE.search(label)) and not bool(_MONETARY_LABEL_GUARD_RE.search(label)))
            )
        )
        # If a count-labeled row also carries a currency marker in its cells (e.g. "$ 100"), skip the table as ambiguous
        non_empty_non_pct = [
            (c, val, ccy_m)
            for c, (st, val, is_pct, ccy_m) in row_parsed
            if st == "ok" and val is not None and not is_pct
        ]
        if has_count_word and non_empty_non_pct and (r.get("_row_has_dollar") or r.get("_row_has_explicit_ccy")):
            return [], [
                f"{rel_path} [{table_title}]: skipped table due to ambiguous count row '{label}' carrying currency symbol"
            ]
        is_count = has_count_word

        # Prefix ambiguous "Basic"/"Diluted" labels with section context
        base_label = label
        if section and re.fullmatch(r"(?:basic|diluted)", label, re.IGNORECASE):
            if is_per_share:
                base_label = f"EPADS - {label}" if "ads" in section.lower() else f"EPS - {label}"
            elif is_shares:
                base_label = f"Weighted-average shares - {label}"

        classified_rows.append(
            {
                "row_num": row_num,
                "r": r,
                "row_parsed": row_parsed,
                "label": label,
                "section": section,
                "lbl_ctx": lbl_ctx,
                "base_label": base_label,
                "is_shares": is_shares,
                "is_per_share": is_per_share,
                "is_count": is_count,
                "has_monetary_hint": bool(
                    _MONETARY_LABEL_GUARD_RE.search(lbl_ctx)
                    or r.get("_row_has_dollar")
                    or r.get("_row_has_explicit_ccy")
                ),
            }
        )

    # Check mixed count-vs-money ambiguity across the table:
    # When a table mixes count rows and money rows, every money row must have a monetary label hint or currency marker.
    has_any_count_row = any(
        cr["is_count"] and any(st == "ok" and not is_pct for _, (st, _v, is_pct, _cm) in cr["row_parsed"])
        for cr in classified_rows
    )
    if has_any_count_row:
        for cr in classified_rows:
            if not cr["is_count"] and not cr["is_shares"] and not cr["is_per_share"]:
                has_non_pct_val = any(st == "ok" and not is_pct for _, (st, _v, is_pct, _cm) in cr["row_parsed"])
                if has_non_pct_val and not cr["has_monetary_hint"]:
                    return [], [
                        f"{rel_path} [{table_title}]: skipped table because row '{cr['label']}' cannot be clearly distinguished between count and monetary amount"
                    ]

    # Duplicate row label disambiguation: same label across distinct sections gets "<section> - <label>";
    # indistinguishable duplicate rows are skipped individually (other rows in the table still emit).
    label_groups: dict[str, list[dict[str, Any]]] = {}
    for cr in classified_rows:
        label_groups.setdefault(cr["base_label"].lower(), []).append(cr)

    kept_rows: list[dict[str, Any]] = []
    for _key, grp in label_groups.items():
        if len(grp) == 1:
            grp[0]["emit_label"] = grp[0]["base_label"]
            kept_rows.append(grp[0])
            continue
        sec_names = [g["section"].rstrip(":：").strip() for g in grp]
        if any(not s for s in sec_names) or len({s.lower() for s in sec_names}) != len(sec_names):
            row_warnings.append(
                f"{rel_path} [{table_title}]: skipped {len(grp)} duplicate indistinguishable row(s) labeled '{grp[0]['base_label']}'"
            )
            continue
        for g, sec_clean in zip(grp, sec_names):
            g["emit_label"] = f"{sec_clean} - {g['base_label']}"
            kept_rows.append(g)

    # Preserve original row order and drop any post-disambiguation collisions individually
    kept_rows.sort(key=lambda item: item["row_num"])
    final_label_counts: dict[str, int] = {}
    for cr in kept_rows:
        lk = cr["emit_label"].lower()
        final_label_counts[lk] = final_label_counts.get(lk, 0) + 1
    dedup_classified: list[dict[str, Any]] = []
    warned_collisions: set[str] = set()
    for cr in kept_rows:
        lk = cr["emit_label"].lower()
        if final_label_counts[lk] > 1:
            if lk not in warned_collisions:
                warned_collisions.add(lk)
                row_warnings.append(
                    f"{rel_path} [{table_title}]: skipped duplicate row label '{cr['emit_label']}' after section disambiguation"
                )
            continue
        dedup_classified.append(cr)

    # Pass 2: Validate scales & currencies across rows BEFORE emitting facts
    staged_facts: list[dict[str, Any]] = []
    seen_non_monetary: dict[tuple[Any, ...], tuple[int | float, int | float]] = {}
    seen_instant_balance: dict[tuple[Any, ...], tuple[int | float, int | float]] = {}

    for cr in dedup_classified:
        row_num = cr["row_num"]
        row_parsed = cr["row_parsed"]
        label = cr["label"]
        section = cr["section"]
        lbl_ctx = cr["lbl_ctx"]
        emit_label = cr["emit_label"]
        is_shares = cr["is_shares"]
        is_per_share = cr["is_per_share"]
        is_count = cr["is_count"]

        row_share_scale = _parse_row_share_scale(lbl_ctx) if is_shares else None
        row_explicit_ccy = _normalize_currency(label)
        section_is_balance = bool(_BALANCE_SHEET_RE.search(section))
        boundary_kind = None if section_is_balance else _classify_balance_boundary_row(label)
        row_statement = "balance" if section_is_balance else statement

        row_staged: list[dict[str, Any]] = []
        skip_this_row = False
        row_pending_nm: list[tuple[tuple[Any, ...], tuple[int | float, int | float]]] = []
        row_pending_inst: list[tuple[tuple[Any, ...], tuple[int | float, int | float]]] = []

        for c, (status, val, is_pct, ccy_mark) in row_parsed:
            if status == "empty" or val is None:
                continue

            col_money_scale = c.get("money_scale")
            col_share_scale = c.get("share_scale")
            col_shares_excepted = bool(c.get("shares_excepted"))

            if is_pct:
                vkind = "percent"
                uscale: int | float = 0.01
                ccy: str | None = None
            elif is_per_share:
                vkind = "per_share"
                uscale = 1
                ccy, ccy_err = _resolve_table_cell_currency(
                    ccy_mark=ccy_mark,
                    row_ccy=row_explicit_ccy,
                    col_ccy=c.get("currency"),
                    table_ccy=table_currency,
                    any_row_has_bare_dollar=any_row_has_bare_dollar,
                    bare_dollar_ambiguous=bare_dollar_ambiguous,
                )
                if ccy is None:
                    return [], [
                        f"{rel_path} [{table_title}]: skipped table due to {ccy_err} at row '{emit_label}', col '{c['header']}'"
                    ]
            elif is_shares:
                vkind = "shares"
                eff_share_scale = row_share_scale or col_share_scale
                if eff_share_scale is None:
                    if col_shares_excepted or col_money_scale is None:
                        # Row-local ambiguity: skip only this share row so monetary/EPS rows in the same table remain intact
                        row_warnings.append(
                            f"{rel_path} [{table_title}]: skipped share row '{emit_label}' due to missing share unit scale"
                        )
                        skip_this_row = True
                        break
                    eff_share_scale = col_money_scale
                uscale = eff_share_scale
                ccy = None
            elif is_count:
                vkind = "count"
                if col_money_scale is None:
                    return [], [
                        f"{rel_path} [{table_title}]: skipped table due to missing unit scale for count row '{emit_label}' at col '{c['header']}'"
                    ]
                uscale = col_money_scale
                ccy = None
            else:
                vkind = "money"
                if col_money_scale is None:
                    return [], [
                        f"{rel_path} [{table_title}]: skipped table due to missing/unrecognized unit scale at col '{c['header']}'"
                    ]
                uscale = col_money_scale
                ccy, ccy_err = _resolve_table_cell_currency(
                    ccy_mark=ccy_mark,
                    row_ccy=row_explicit_ccy,
                    col_ccy=c.get("currency"),
                    table_ccy=table_currency,
                    any_row_has_bare_dollar=any_row_has_bare_dollar,
                    bare_dollar_ambiguous=bare_dollar_ambiguous,
                )
                if ccy is None:
                    return [], [
                        f"{rel_path} [{table_title}]: skipped table due to {ccy_err} at row '{emit_label}', col '{c['header']}'"
                    ]

            eff_p = dict(c["period"])
            if section_is_balance:
                eff_p = _make_period_dict(period_type="instant", start=None, end=eff_p["end"], span="instant")
            elif boundary_kind is not None:
                resolved_p, b_err = _resolve_balance_boundary_period(eff_p, boundary_kind, fye_month)
                if resolved_p is None:
                    row_warnings.append(
                        f"{rel_path} [{table_title}]: skipped row '{emit_label}' ({b_err})"
                    )
                    skip_this_row = True
                    break
                eff_p = resolved_p

            # Deduplicate identical non-monetary facts across dual-currency columns for same period;
            # if a count/shares/percent row has CONFLICTING values across currency columns, skip the whole table.
            if vkind in ("count", "shares", "percent"):
                nm_key = (emit_label, eff_p["type"], eff_p["start"], eff_p["end"], eff_p["span"], vkind)
                existing_nm = seen_non_monetary.get(nm_key)
                if existing_nm is None:
                    for pk, pv in row_pending_nm:
                        if pk == nm_key:
                            existing_nm = pv
                            break
                if existing_nm is not None:
                    prev_val, prev_scale = existing_nm
                    if prev_val != val or prev_scale != uscale:
                        return [], [
                            f"{rel_path} [{table_title}]: skipped table due to conflicting {vkind} values across columns for '{emit_label}' ({prev_val} vs {val})"
                        ]
                    continue
                row_pending_nm.append((nm_key, (val, uscale)))

            # Deduplicate identical opening/closing instant balance facts across overlapping 3M/6M/9M columns
            if boundary_kind is not None and eff_p["type"] == "instant":
                inst_key = (emit_label, eff_p["end"], ccy, vkind)
                existing_inst = seen_instant_balance.get(inst_key)
                if existing_inst is None:
                    for pk, pv in row_pending_inst:
                        if pk == inst_key:
                            existing_inst = pv
                            break
                if existing_inst is not None:
                    prev_val, prev_scale = existing_inst
                    if prev_val != val or prev_scale != uscale:
                        row_warnings.append(
                            f"{rel_path} [{table_title}]: skipped balance row '{emit_label}' due to conflicting values at {eff_p['end']} ({prev_val} vs {val})"
                        )
                        skip_this_row = True
                        break
                    continue
                row_pending_inst.append((inst_key, (val, uscale)))

            col_loc = f"{eff_p['end']} ({eff_p['span']})" + (f" {ccy}" if ccy else "")
            row_staged.append(
                {
                    "source_id": source_id,
                    "concept": None,
                    "label": emit_label,
                    "statement": row_statement,
                    "dimension": None,
                    "period": eff_p,
                    "value": val,
                    "unit_scale": uscale,
                    "currency": ccy,
                    "value_kind": vkind,
                    "derived": False,
                    "restated": False,
                    "locator": {
                        "table": table_title,
                        "row": row_num,
                        "col": col_loc,
                    },
                }
            )

        if not skip_this_row:
            for pk, pv in row_pending_nm:
                seen_non_monetary[pk] = pv
            for pk, pv in row_pending_inst:
                seen_instant_balance[pk] = pv
            staged_facts.extend(row_staged)

    facts.extend(staged_facts)
    return facts, row_warnings


def _resolve_table_cell_currency(
    *,
    ccy_mark: str | None,
    row_ccy: str | None,
    col_ccy: str | None,
    table_ccy: str | None,
    any_row_has_bare_dollar: bool,
    bare_dollar_ambiguous: bool,
) -> tuple[str | None, str]:
    """Resolve currency strictly: explicit cell > column > row > table > unambiguous bare '$'.

    Never defaults to USD when currency is missing or bare '$' is ambiguous.
    """
    if ccy_mark and ccy_mark != "$":
        return ccy_mark, ""
    if col_ccy:
        return col_ccy, ""
    if row_ccy:
        return row_ccy, ""
    if table_ccy:
        return table_ccy, ""
    if ccy_mark == "$" or any_row_has_bare_dollar:
        if bare_dollar_ambiguous:
            return None, "ambiguous bare '$' currency (multiple or non-USD dollar currencies present in document)"
        return "USD", ""
    return None, "missing/unrecognized currency"


# ---------------------------------------------------------------------------
# HTML <table> parser (stdlib html.parser, supports colspan & rowspan)
# ---------------------------------------------------------------------------


class _HTMLTableExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tables: list[dict[str, Any]] = []
        self._in_table = 0
        self._in_cell = False
        self._in_sup_sub = 0
        self._cell_buf: list[str] = []
        self._cell_colspan = 1
        self._cell_rowspan = 1
        self._cell_is_th = False
        self._cur_rows: list[list[dict[str, Any]]] = []
        self._cur_row: list[dict[str, Any]] = []
        self._pre_text_buf: list[str] = []
        self._cur_block_text: list[str] = []
        self._skip_depth = 0
        self._cur_table_context: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "table":
            if self._in_table == 0:
                self._flush_pre_line()
                self._cur_rows = []
                self._cur_table_context = list(self._pre_text_buf[-6:])
            self._in_table += 1
        elif self._in_table == 1 and t == "tr":
            self._cur_row = []
        elif self._in_table == 1 and t in ("td", "th"):
            self._in_cell = True
            self._in_sup_sub = 0
            self._cell_buf = []
            self._cell_is_th = t == "th"
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            try:
                self._cell_colspan = max(1, int(attr_map.get("colspan") or 1))
            except ValueError:
                self._cell_colspan = 1
            try:
                self._cell_rowspan = max(1, int(attr_map.get("rowspan") or 1))
            except ValueError:
                self._cell_rowspan = 1
        elif self._in_cell and t in ("sup", "sub"):
            # Exclude HTML <sup>/<sub> footnote markers from cell text so they never merge into numbers
            self._in_sup_sub += 1
        elif t in ("p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "br", "caption") and self._in_table == 0:
            self._flush_pre_line()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style"):
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return
        if self._in_cell and t in ("sup", "sub"):
            self._in_sup_sub = max(0, self._in_sup_sub - 1)
            return
        if self._in_table == 1 and t in ("td", "th") and self._in_cell:
            self._cur_row.append(
                {
                    "text": _clean_ws("".join(self._cell_buf)),
                    "colspan": self._cell_colspan,
                    "rowspan": self._cell_rowspan,
                    "is_th": self._cell_is_th,
                }
            )
            self._in_cell = False
            self._in_sup_sub = 0
            self._cell_buf = []
        elif self._in_table == 1 and t == "tr":
            if self._cur_row:
                self._cur_rows.append(self._cur_row)
            self._cur_row = []
        elif t == "table" and self._in_table > 0:
            self._in_table -= 1
            if self._in_table == 0 and self._cur_rows:
                self.tables.append(
                    {
                        "context": list(self._cur_table_context),
                        "raw_rows": self._cur_rows,
                        "truncated": False,
                    }
                )
                self._cur_rows = []
        elif t in ("p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "caption") and self._in_table == 0:
            self._flush_pre_line()

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_cell:
            if self._in_sup_sub == 0:
                self._cell_buf.append(data)
        elif self._in_table == 0:
            self._cur_block_text.append(data)

    def finalize_eof(self) -> None:
        """Flush any unclosed <table> at EOF as a truncated table so it is warned and skipped."""
        if self._in_table > 0:
            if self._in_cell and self._cell_buf:
                self._cur_row.append(
                    {
                        "text": _clean_ws("".join(self._cell_buf)),
                        "colspan": self._cell_colspan,
                        "rowspan": self._cell_rowspan,
                        "is_th": self._cell_is_th,
                    }
                )
            if self._cur_row:
                self._cur_rows.append(self._cur_row)
            if self._cur_rows:
                self.tables.append(
                    {
                        "context": list(self._cur_table_context),
                        "raw_rows": self._cur_rows,
                        "truncated": True,
                    }
                )
            self._in_table = 0
            self._in_cell = False
            self._cur_row = []
            self._cur_rows = []

    def _flush_pre_line(self) -> None:
        txt = _clean_ws("".join(self._cur_block_text))
        self._cur_block_text = []
        if txt:
            self._pre_text_buf.append(txt)
            if len(self._pre_text_buf) > 20:
                self._pre_text_buf = self._pre_text_buf[-20:]


def _expand_html_grid(raw_rows: list[list[dict[str, Any]]]) -> list[list[str]]:
    grid: list[list[str | None]] = []
    for r_idx, row in enumerate(raw_rows):
        while len(grid) <= r_idx:
            grid.append([])
        c_idx = 0
        for cell in row:
            while c_idx < len(grid[r_idx]) and grid[r_idx][c_idx] is not None:
                c_idx += 1
            txt = cell["text"]
            cspan = cell["colspan"]
            rspan = cell["rowspan"]
            for dr in range(rspan):
                while len(grid) <= r_idx + dr:
                    grid.append([])
                target = grid[r_idx + dr]
                while len(target) < c_idx + cspan:
                    target.append(None)
                for dc in range(cspan):
                    target[c_idx + dc] = txt if dr == 0 else ""
            c_idx += cspan
    width = max((len(r) for r in grid), default=0)
    return [[(row[i] or "") if i < len(row) else "" for i in range(width)] for row in grid]


def _split_html_header_and_body(grid: list[list[str]]) -> tuple[list[list[str]], list[list[str]]]:
    if len(grid) < 2:
        return [], []
    split_at = 1
    while split_at < len(grid) and _is_subheader_row(grid[split_at]):
        split_at += 1
    return grid[:split_at], grid[split_at:]


# ---------------------------------------------------------------------------
# Markdown pipe-table extractor
# ---------------------------------------------------------------------------

_MD_SEP_RE = re.compile(r"^[\s|:\-]+$")


def _split_md_pipe_row(line: str) -> list[str]:
    """Split a Markdown pipe row preserving interior empty cells and escaped ``\\|``."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith(r"\|"):
        s = s[:-1]
    cells: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(s):
        if s[i] == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            buf.append("|")
            i += 2
            continue
        if s[i] == "|":
            cells.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(s[i])
        i += 1
    cells.append("".join(buf).strip())
    return cells


def _table_title_from_context(context_lines: list[str], table_idx: int) -> str:
    caption_lines = _filter_caption_lines_for_units(context_lines)
    return next(
        (ln for ln in reversed(caption_lines) if ln and not ln.startswith(("(", "（")) and ln.lower() != "unaudited"),
        f"table_{table_idx}",
    )


def _has_truncated_pipe_row(raw_block: list[str], sep_idx: int) -> bool:
    """Detect a Markdown pipe row cut off mid-number (missing closing pipe when header/separator use outer pipes)."""
    hdr_has_outer_pipe = raw_block[0].strip().endswith("|") and raw_block[sep_idx].strip().endswith("|")
    if not hdr_has_outer_pipe:
        return False
    for raw_ln in raw_block[sep_idx + 1 :]:
        s = raw_ln.strip()
        if not s or _MD_SEP_RE.match(s):
            continue
        if not s.endswith("|") and re.search(r"\d\s*$", s):
            return True
    return False


def _extract_markdown_tables(
    *,
    text: str,
    source_id: str,
    fye_month: int | None,
    doc_dollar_families: set[str],
    rel_path: str,
    source_truncated: bool = False,
) -> tuple[list[dict[str, Any]], list[str], int]:
    """Extract facts from Markdown pipe tables (requiring a ``| --- |`` separator row).

    Returns ``(facts, warnings, valid_table_blocks_seen)``.
    """
    lines = text.splitlines()
    candidates: list[dict[str, Any]] = []

    i = 0
    n = len(lines)
    while i < n:
        if "|" not in lines[i]:
            i += 1
            continue
        start = i
        raw_block: list[str] = []
        while i < n and "|" in lines[i]:
            raw_block.append(lines[i])
            i += 1

        # Require a Markdown table separator row (e.g. | --- | --- |)
        sep_positions = [idx for idx, ln in enumerate(raw_block) if _MD_SEP_RE.match(ln.strip()) and "-" in ln]
        if not sep_positions or sep_positions[0] == 0:
            continue

        sep_idx = sep_positions[0]
        raw_headers = [_split_md_pipe_row(ln) for ln in raw_block[:sep_idx]]
        raw_after = [_split_md_pipe_row(ln) for ln in raw_block[sep_idx + 1 :] if not _MD_SEP_RE.match(ln.strip())]
        full_grid = raw_headers + raw_after
        if not raw_after or _is_layout_or_footnote_table(full_grid):
            continue

        # Absorb leading sub-header rows right below `| --- |` (dates, currencies, unit lines)
        sub_end = 0
        while sub_end < len(raw_after) and _is_subheader_row(raw_after[sub_end]):
            sub_end += 1
        header_rows = raw_headers + raw_after[:sub_end]
        body_rows = raw_after[sub_end:]
        ctx = [lines[j] for j in range(max(0, start - 6), start)]
        candidates.append(
            {
                "table_idx": len(candidates) + 1,
                "header_rows": header_rows,
                "body_rows": body_rows,
                "context_lines": ctx,
                "row_truncated": _has_truncated_pipe_row(raw_block, sep_idx),
            }
        )

    facts: list[dict[str, Any]] = []
    warnings: list[str] = []
    valid_tables_seen = len(candidates)
    title_counts: dict[str, int] = defaultdict(int)
    for cand in candidates:
        title_counts[_table_title_from_context(cand["context_lines"], cand["table_idx"])] += 1
    title_seen: dict[str, int] = defaultdict(int)

    for idx_in_list, cand in enumerate(candidates):
        t_idx = cand["table_idx"]
        raw_title = _table_title_from_context(cand["context_lines"], t_idx)
        title_seen[raw_title] += 1
        title = f"{raw_title} (#{title_seen[raw_title]})" if title_counts[raw_title] > 1 else raw_title
        if source_truncated and idx_in_list == valid_tables_seen - 1:
            warnings.append(
                f"{rel_path} [{title}]: skipped last table because source text is truncated"
            )
            continue
        if cand["row_truncated"]:
            warnings.append(
                f"{rel_path} [{title}]: skipped table due to row truncated at numeric value"
            )
            continue

        tf, tw = _parse_grid_table(
            header_rows=cand["header_rows"],
            body_rows=cand["body_rows"],
            context_lines=cand["context_lines"],
            source_id=source_id,
            table_idx=t_idx,
            fye_month=fye_month,
            doc_dollar_families=doc_dollar_families,
            rel_path=rel_path,
        )
        if title_counts[raw_title] > 1:
            for item in tf:
                if isinstance(item.get("locator"), dict):
                    item["locator"]["table"] = title
        facts.extend(tf)
        warnings.extend(tw)

    return facts, warnings, valid_tables_seen


def _extract_tables_from_text(
    *,
    text: str,
    source_id: str,
    fye_month: int | None,
    rel_path: str,
    declared_format: str | None = None,
    source_truncated: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Extract facts ONLY from HTML ``<table>`` or Markdown pipe tables.

    Fixed-width plain text (e.g. ``format='text'``) is rejected as a whole source with a warning
    instructing the caller to re-fetch with ``format='markdown'``.
    """
    if not text or not text.strip():
        return [], [f"{rel_path}: empty table source text"]

    if declared_format and declared_format.strip().lower() == "text":
        return [], [
            f"{rel_path}: fixed-width text source (format='text') is not supported; re-fetch with format='markdown'"
        ]

    # Also detect explicit truncation marker at end of text
    stripped_tail = text.rstrip()
    if re.search(r"(?:\.\.\.|\u2026|[\[(<]\s*truncated\s*[\])>])$", stripped_tail, re.IGNORECASE):
        source_truncated = True

    doc_dollar_families = _detect_doc_dollar_families(text)

    # Branch 1: HTML document with <table>
    if re.search(r"<table\b", text, re.IGNORECASE):
        parser = _HTMLTableExtractor()
        parser.feed(text)
        parser.finalize_eof()
        valid_html_tables: list[tuple[int, dict[str, Any], list[list[str]]]] = []
        for t_idx, tbl in enumerate(parser.tables, 1):
            grid = _expand_html_grid(tbl["raw_rows"])
            if _is_layout_or_footnote_table(grid) and not tbl.get("truncated"):
                continue
            valid_html_tables.append((t_idx, tbl, grid))

        facts: list[dict[str, Any]] = []
        warnings: list[str] = []
        html_title_counts: dict[str, int] = defaultdict(int)
        for t_idx, tbl, _ in valid_html_tables:
            html_title_counts[_table_title_from_context(tbl["context"], t_idx)] += 1
        html_title_seen: dict[str, int] = defaultdict(int)
        for pos, (t_idx, tbl, grid) in enumerate(valid_html_tables):
            raw_title = _table_title_from_context(tbl["context"], t_idx)
            html_title_seen[raw_title] += 1
            title = f"{raw_title} (#{html_title_seen[raw_title]})" if html_title_counts[raw_title] > 1 else raw_title
            if tbl.get("truncated") or (source_truncated and pos == len(valid_html_tables) - 1):
                warnings.append(
                    f"{rel_path} [{title}]: skipped table because source HTML table is truncated"
                )
                continue
            header_rows, body_rows = _split_html_header_and_body(grid)
            tf, tw = _parse_grid_table(
                header_rows=header_rows,
                body_rows=body_rows,
                context_lines=tbl["context"],
                source_id=source_id,
                table_idx=t_idx,
                fye_month=fye_month,
                doc_dollar_families=doc_dollar_families,
                rel_path=rel_path,
            )
            if html_title_counts[raw_title] > 1:
                for item in tf:
                    if isinstance(item.get("locator"), dict):
                        item["locator"]["table"] = title
            facts.extend(tf)
            warnings.extend(tw)
        return facts, warnings

    # Branch 2: Markdown pipe tables
    md_facts, md_warnings, valid_tables_seen = _extract_markdown_tables(
        text=text,
        source_id=source_id,
        fye_month=fye_month,
        doc_dollar_families=doc_dollar_families,
        rel_path=rel_path,
        source_truncated=source_truncated,
    )
    if valid_tables_seen == 0:
        return [], [
            f"{rel_path}: no Markdown pipe tables or HTML tables found (fixed-width plain text is skipped; re-fetch with format='markdown')"
        ]

    return md_facts, md_warnings


def _extract_table_file(
    path: Path,
    workspace_dir: Path,
    fye_month: int | None,
    filing_index: dict[str, dict[str, Any]],
    sources_by_id: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Load a table source file (JSON with ``text``, or ``.md``/``.html``/``.txt``) and extract facts."""
    rel_path = _rel_workspace_path(path, workspace_dir)
    warnings: list[str] = []

    form: str | None = None
    doc_type: str | None = None
    filed: str | None = None
    accn: str | None = None
    url: str | None = None
    declared_format: str | None = None
    source_truncated = False
    text = ""

    if path.suffix.lower() == ".json":
        try:
            raw = _load_json_file(path)
        except Exception as exc:
            return [], [f"{rel_path}: failed to read JSON ({exc})"]
        if not isinstance(raw, dict):
            return [], [f"{rel_path}: expected JSON object"]
        form = _clean_optional_str(raw.get("form"))
        filed_raw = _clean_optional_str(raw.get("filing_date"))
        filed = filed_raw[:10] if filed_raw else None
        accn = _clean_optional_str(raw.get("accession_no"))
        declared_format = _clean_optional_str(raw.get("format"))
        selected = raw.get("selected") if isinstance(raw.get("selected"), dict) else {}
        doc_type = _clean_optional_str(selected.get("document_type"))
        url = _clean_optional_str(selected.get("url"))
        if not url and accn and accn in filing_index:
            url = filing_index[accn].get("url")
        text = str(raw.get("text") or "")
        if raw.get("truncated"):
            source_truncated = True
            warnings.append(
                f"{rel_path}: source text was truncated ({len(text)} of {raw.get('total_chars')} chars)"
            )
    else:
        try:
            text = path.read_text(encoding="utf-8")
        except Exception as exc:
            return [], [f"{rel_path}: failed to read text file ({exc})"]

    id_parts = [p for p in (form, doc_type, accn or filed) if p]
    source_id = "-".join(p.replace("/", "-") for p in id_parts) if id_parts else f"table-{path.stem}"
    if source_id in sources_by_id:
        suffix = 2
        while f"{source_id}-{suffix}" in sources_by_id:
            suffix += 1
        source_id = f"{source_id}-{suffix}"

    sources_by_id[source_id] = {
        "source_id": source_id,
        "kind": "table",
        "form": form,
        "document_type": doc_type,
        "accession_no": accn,
        "filed": filed,
        "url": url,
        "path": rel_path,
    }

    tf, tw = _extract_tables_from_text(
        text=text,
        source_id=source_id,
        fye_month=fye_month,
        rel_path=rel_path,
        declared_format=declared_format,
        source_truncated=source_truncated,
    )
    return tf, warnings + tw


# ---------------------------------------------------------------------------
# Auto-classification & snapshot orchestration
# ---------------------------------------------------------------------------


def _classify_source_file(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in (".txt", ".md", ".html", ".htm"):
        return "table"
    if ext == ".json":
        try:
            data = _load_json_file(path)
        except Exception:
            return "table"
        if isinstance(data, dict):
            if "text" in data and isinstance(data.get("text"), str):
                return "table"
            if "concepts" in data:
                return "company_facts"
            if isinstance(data.get("data"), list) and data["data"] and isinstance(data["data"][0], dict):
                d0 = data["data"][0]
                if "concepts" in d0:
                    return "company_facts"
                if "statements" in d0:
                    return "financials"
                if "accession_no" in d0 and "form" in d0 and "statements" not in d0:
                    return "filings"
            if isinstance(data.get("rows"), list) and data["rows"] and isinstance(data["rows"][0], dict):
                if "statements" in data["rows"][0] or "error" in data["rows"][0]:
                    return "financials"
                if "accession_no" in data["rows"][0] and "form" in data["rows"][0]:
                    return "filings"
    return "table"


def build_snapshot(
    *,
    workspace_dir: Path,
    ticker: str,
    period: str,
    fiscal_year_end_month: int | None = None,
    company_facts_paths: list[Path] | None = None,
    financials_paths: list[Path] | None = None,
    filings_paths: list[Path] | None = None,
    table_paths: list[Path] | None = None,
    source_paths: list[Path] | None = None,
    input_dir: Path | None = None,
) -> dict[str, Any]:
    """Build a normalized disclosure snapshot dict from local workspace files."""
    ticker_clean = ticker.strip().upper()
    period_clean = period.strip()
    if not ticker_clean:
        raise ValueError("ticker must be non-empty")
    if not period_clean:
        raise ValueError("period must be non-empty")
    if fiscal_year_end_month is not None and not (1 <= int(fiscal_year_end_month) <= 12):
        raise ValueError("fiscal_year_end_month must be between 1 and 12")

    cf_list = [Path(p) for p in (company_facts_paths or [])]
    fin_list = [Path(p) for p in (financials_paths or [])]
    fil_list = [Path(p) for p in (filings_paths or [])]
    tbl_list = [Path(p) for p in (table_paths or [])]

    for sp in sorted((Path(p) for p in (source_paths or [])), key=lambda p: p.as_posix()):
        kind = _classify_source_file(sp)
        if kind == "company_facts":
            cf_list.append(sp)
        elif kind == "financials":
            fin_list.append(sp)
        elif kind == "filings":
            fil_list.append(sp)
        else:
            tbl_list.append(sp)

    if input_dir is not None:
        scan_dir = Path(input_dir)
    elif not (cf_list or fin_list or fil_list or tbl_list):
        scan_dir = workspace_dir / "data" / "filings" / ticker_clean / period_clean
    else:
        scan_dir = None

    if scan_dir is not None and scan_dir.is_dir():
        for fp in sorted(scan_dir.iterdir(), key=lambda p: p.name):
            if not fp.is_file() or fp.name.startswith("."):
                continue
            if fp.suffix.lower() not in (".json", ".txt", ".md", ".html", ".htm"):
                continue
            kind = _classify_source_file(fp)
            if kind == "company_facts" and fp not in cf_list:
                cf_list.append(fp)
            elif kind == "financials" and fp not in fin_list:
                fin_list.append(fp)
            elif kind == "filings" and fp not in fil_list:
                fil_list.append(fp)
            elif kind == "table" and fp not in tbl_list:
                tbl_list.append(fp)

    all_inputs = cf_list + fin_list + tbl_list
    missing = [p for p in all_inputs + fil_list if not p.is_file()]
    if missing:
        raise FileNotFoundError(f"Disclosure input file(s) not found: {', '.join(str(p) for p in missing)}")
    if not all_inputs:
        raise FileNotFoundError(f"No disclosure source files found for {ticker_clean} {period_clean}")

    cf_list.sort(key=lambda p: p.as_posix())
    fin_list.sort(key=lambda p: p.as_posix())
    fil_list.sort(key=lambda p: p.as_posix())
    tbl_list.sort(key=lambda p: p.as_posix())

    filing_index = _build_filing_meta_index(fil_list, [])
    sources_by_id: dict[str, dict[str, Any]] = {}
    accession_currencies: dict[str, set[str]] = {}
    all_facts: list[dict[str, Any]] = []
    all_warnings: list[str] = []

    inferred_fye: int | None = None

    # 1. Process company_facts.json first (provides per-accession currency & FYE month)
    for cf_path in cf_list:
        cf_facts, cf_warns, cf_fye = _extract_company_facts(
            path=cf_path,
            workspace_dir=workspace_dir,
            filing_index=filing_index,
            sources_by_id=sources_by_id,
            accession_currencies=accession_currencies,
        )
        all_facts.extend(cf_facts)
        all_warnings.extend(cf_warns)
        if inferred_fye is None and cf_fye is not None:
            inferred_fye = cf_fye

    # Do NOT assume 12 when fiscal_year_end_month is unknown (leave None so fiscal-dependent periods skip safely)
    eff_fye: int | None = int(fiscal_year_end_month) if fiscal_year_end_month is not None else inferred_fye

    # 2. Process financials.json
    for fin_path in fin_list:
        fin_facts, fin_warns = _extract_financials(
            path=fin_path,
            workspace_dir=workspace_dir,
            fye_month=eff_fye,
            filing_index=filing_index,
            sources_by_id=sources_by_id,
            accession_currencies=accession_currencies,
        )
        all_facts.extend(fin_facts)
        all_warnings.extend(fin_warns)

    # 3. Process Markdown / HTML table sources
    for tbl_path in tbl_list:
        tbl_facts, tbl_warns = _extract_table_file(
            path=tbl_path,
            workspace_dir=workspace_dir,
            fye_month=eff_fye,
            filing_index=filing_index,
            sources_by_id=sources_by_id,
        )
        all_facts.extend(tbl_facts)
        all_warnings.extend(tbl_warns)

    pad_width = max(4, len(str(len(all_facts))))
    numbered_facts: list[dict[str, Any]] = []
    for idx, fact in enumerate(all_facts, 1):
        numbered_facts.append({"fact_id": f"f{idx:0{pad_width}d}", **fact})

    sources_list = [sources_by_id[k] for k in sorted(sources_by_id.keys())]

    return {
        "schema_version": SCHEMA_VERSION,
        "ticker": ticker_clean,
        "period": period_clean,
        "fiscal_year_end_month": eff_fye,
        "sources": sources_list,
        "facts": numbered_facts,
        "warnings": all_warnings,
    }


def default_snapshot_path(workspace_dir: Path, ticker: str, period: str) -> Path:
    safe_ticker = re.sub(r"[^A-Za-z0-9._-]", "_", ticker.strip().upper())
    safe_period = re.sub(r"[^A-Za-z0-9._-]", "_", period.strip())
    return workspace_dir / "data" / "actuals" / safe_ticker / f"{safe_period}.snapshot.json"


def default_mapping_path(workspace_dir: Path, ticker: str) -> Path:
    safe_ticker = re.sub(r"[^A-Za-z0-9._-]", "_", ticker.strip().upper())
    return workspace_dir / "data" / "actuals" / safe_ticker / "mapping.json"


def default_mapping_report_path(workspace_dir: Path, ticker: str) -> Path:
    safe_ticker = re.sub(r"[^A-Za-z0-9._-]", "_", ticker.strip().upper())
    return workspace_dir / "data" / "actuals" / safe_ticker / "mapping-report.md"


def default_plan_path(workspace_dir: Path, ticker: str) -> Path:
    safe_ticker = re.sub(r"[^A-Za-z0-9._-]", "_", ticker.strip().upper())
    return workspace_dir / "data" / "actuals" / safe_ticker / "actuals_plan.json"


def default_fill_report_path(workspace_dir: Path, ticker: str) -> Path:
    safe_ticker = re.sub(r"[^A-Za-z0-9._-]", "_", ticker.strip().upper())
    return workspace_dir / "data" / "actuals" / safe_ticker / "actuals-fill-report.md"


# ---------------------------------------------------------------------------
# P2 Step 3: Line-item mapping (`map` subcommand, §3.4 & §4.2–§4.5)
# ---------------------------------------------------------------------------

# Generic bilingual (EN/ZH) financial-statement synonym groups.
# Strictly standard accounting / reporting terms; zero issuer-specific jargon.
_GENERIC_SYNONYM_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    # Income Statement
    (
        "revenue",
        (
            "revenue",
            "revenues",
            "total revenue",
            "total revenues",
            "net revenue",
            "net revenues",
            "total net revenue",
            "total net revenues",
            "sales",
            "net sales",
            "total sales",
            "turnover",
            "operating revenue",
            "operating revenues",
            "营业收入",
            "营业总收入",
            "总收入",
            "净收入",
            "主营业务收入",
            "收入",
        ),
    ),
    (
        "cost_of_revenue",
        (
            "cost of revenue",
            "cost of revenues",
            "cost of sales",
            "cost of goods sold",
            "cogs",
            "cost of services",
            "cost of products",
            "cost of goods and services",
            "营业成本",
            "主营业务成本",
            "销售成本",
            "收入成本",
        ),
    ),
    (
        "gross_profit",
        (
            "gross profit",
            "gross income",
            "毛利",
            "毛利润",
        ),
    ),
    (
        "gross_margin",
        (
            "gross margin",
            "gross profit margin",
            "毛利率",
        ),
    ),
    (
        "research_and_development",
        (
            "research and development",
            "r&d",
            "research and development expense",
            "research and development expenses",
            "product development",
            "product development expense",
            "product development expenses",
            "technology and development",
            "研发费用",
            "研发开支",
            "产品开发费用",
            "技术及开发费用",
        ),
    ),
    (
        "sales_and_marketing",
        (
            "sales and marketing",
            "s&m",
            "selling and marketing",
            "sales and marketing expense",
            "sales and marketing expenses",
            "selling and marketing expense",
            "selling and marketing expenses",
            "selling expenses",
            "marketing expenses",
            "销售费用",
            "销售及营销费用",
            "销售及市场费用",
            "营销费用",
        ),
    ),
    (
        "general_and_administrative",
        (
            "general and administrative",
            "g&a",
            "general and administrative expense",
            "general and administrative expenses",
            "administrative expenses",
            "管理费用",
            "一般及行政费用",
            "行政费用",
        ),
    ),
    (
        "sga",
        (
            "selling general and administrative",
            "selling general and administrative expenses",
            "sg&a",
            "sga",
            "销售及管理费用",
        ),
    ),
    (
        "depreciation_and_amortization",
        (
            "depreciation and amortization",
            "d&a",
            "depreciation amortization",
            "折旧与摊销",
            "折旧及摊销",
        ),
    ),
    (
        "amortization_of_intangibles",
        (
            "amortization of intangible assets",
            "amortization of intangibles",
            "无形资产摊销",
        ),
    ),
    (
        "stock_based_compensation",
        (
            "stock based compensation",
            "stock based compensation expense",
            "share based compensation",
            "share based compensation expense",
            "sbc",
            "equity based compensation",
            "股权激励费用",
            "股份支付费用",
        ),
    ),
    (
        "total_operating_expenses",
        (
            "total operating expenses",
            "operating expenses",
            "total costs and expenses",
            "total operating costs and expenses",
            "营业费用合计",
            "经营费用合计",
            "总营业费用",
            "总成本及费用",
        ),
    ),
    (
        "operating_income",
        (
            "operating income",
            "income from operations",
            "operating profit",
            "operating income loss",
            "income loss from operations",
            "loss from operations",
            "operating loss",
            "营业利润",
            "经营利润",
            "运营利润",
        ),
    ),
    (
        "operating_margin",
        (
            "operating margin",
            "operating profit margin",
            "营业利润率",
            "经营利润率",
        ),
    ),
    (
        "interest_income",
        (
            "interest income",
            "interest income net",
            "利息收入",
        ),
    ),
    (
        "interest_expense",
        (
            "interest expense",
            "finance costs",
            "interest and finance costs",
            "利息费用",
            "财务费用",
        ),
    ),
    (
        "other_income_expense",
        (
            "other income expense net",
            "other income net",
            "other income",
            "other expense",
            "other nonoperating income expense",
            "其他收入",
            "其他损益",
            "其他收益净额",
        ),
    ),
    (
        "income_before_tax",
        (
            "income before income taxes",
            "income loss before income taxes",
            "income before tax",
            "profit before tax",
            "earnings before tax",
            "ebt",
            "pretax income",
            "loss before income taxes",
            "利润总额",
            "税前利润",
        ),
    ),
    (
        "income_tax",
        (
            "provision for income taxes",
            "provision for benefit from income taxes",
            "income tax expense",
            "income tax benefit",
            "income tax expenses",
            "income taxes",
            "所得税费用",
            "所得税",
        ),
    ),
    (
        "effective_tax_rate",
        (
            "effective tax rate",
            "gaap effective tax rate",
            "tax rate",
            "实际税率",
            "有效税率",
        ),
    ),
    (
        "net_income_parent",
        (
            "net income attributable to stockholders",
            "net income attributable to shareholders",
            "net income attributable to common stockholders",
            "net income attributable to ordinary shareholders",
            "net income attributable to parent",
            "net income loss attributable to stockholders",
            "net income loss attributable to shareholders",
            "net profit attributable to shareholders",
            "归母净利润",
            "归属于母公司股东的净利润",
            "归属于普通股股东的净利润",
        ),
    ),
    (
        "net_income_consolidated",
        (
            "net income",
            "net profit",
            "net loss",
            "net income loss",
            "profit loss",
            "net income including non controlling interests",
            "净利润",
        ),
    ),
    (
        "net_margin",
        (
            "net margin",
            "net profit margin",
            "净利率",
            "净利润率",
        ),
    ),
    (
        "ebitda",
        (
            "ebitda",
            "息税折旧摊销前利润",
        ),
    ),
    (
        "adjusted_ebitda",
        (
            "adjusted ebitda",
            "adj ebitda",
            "non gaap ebitda",
            "经调整ebitda",
            "调整后ebitda",
        ),
    ),
    (
        "non_gaap_net_income",
        (
            "non gaap net income",
            "adjusted net income",
            "non gaap net profit",
            "经调整净利润",
            "非公认会计准则净利润",
        ),
    ),
    (
        "non_gaap_operating_income",
        (
            "non gaap operating income",
            "adjusted operating income",
            "non gaap income from operations",
            "经调整营业利润",
            "非公认会计准则营业利润",
        ),
    ),
    (
        "eps_basic",
        (
            "basic eps",
            "eps basic",
            "earnings per share basic",
            "basic earnings per share",
            "net income per share basic",
            "basic net income per share",
            "gaap basic eps",
            "基本每股收益",
            "基本每股盈利",
        ),
    ),
    (
        "eps_diluted",
        (
            "diluted eps",
            "eps diluted",
            "earnings per share diluted",
            "diluted earnings per share",
            "net income per share diluted",
            "diluted net income per share",
            "gaap diluted eps",
            "稀释每股收益",
            "摊薄每股收益",
            "稀释每股盈利",
        ),
    ),
    (
        "epads_diluted",
        (
            "diluted epads",
            "epads diluted",
            "diluted earnings per ads",
            "earnings per ads diluted",
            "net income per ads diluted",
            "稀释每份ads收益",
        ),
    ),
    (
        "shares_basic",
        (
            "basic shares",
            "weighted average shares basic",
            "weighted average basic shares",
            "basic weighted average shares",
            "weighted average number of basic shares",
            "weighted average number of shares outstanding basic",
            "基本加权平均股数",
            "基本股数",
        ),
    ),
    (
        "shares_diluted",
        (
            "diluted shares",
            "weighted average shares diluted",
            "weighted average diluted shares",
            "weighted average diluted shares outstanding",
            "diluted weighted average shares",
            "weighted average number of diluted shares",
            "weighted average number of diluted shares outstanding",
            "稀释加权平均股数",
            "摊薄加权平均股数",
            "稀释股数",
        ),
    ),
    # Balance Sheet
    (
        "cash_and_equivalents",
        (
            "cash and cash equivalents",
            "cash and cash equivalents at carrying value",
            "cash",
            "cash equivalents",
            "货币资金",
            "现金及现金等价物",
        ),
    ),
    (
        "short_term_investments",
        (
            "short term investments",
            "marketable securities",
            "short term marketable securities",
            "短期投资",
            "交易性金融资产",
        ),
    ),
    (
        "restricted_cash",
        (
            "restricted cash",
            "restricted cash and cash equivalents",
            "受限现金",
            "受限制现金",
        ),
    ),
    (
        "accounts_receivable",
        (
            "accounts receivable",
            "accounts receivable net",
            "accounts receivable net current",
            "trade receivables",
            "receivables",
            "应收账款",
            "应收账款净额",
        ),
    ),
    (
        "inventory",
        (
            "inventories",
            "inventory",
            "存货",
        ),
    ),
    (
        "prepaid_and_other_current",
        (
            "prepaid expenses and other current assets",
            "prepayments and other current assets",
            "other current assets",
            "预付款项及其他流动资产",
            "其他流动资产",
        ),
    ),
    (
        "total_current_assets",
        (
            "total current assets",
            "current assets",
            "流动资产合计",
        ),
    ),
    (
        "ppe",
        (
            "property and equipment",
            "property and equipment net",
            "property plant and equipment",
            "property plant and equipment net",
            "fixed assets",
            "固定资产",
            "物业及设备净额",
        ),
    ),
    (
        "operating_lease_rou",
        (
            "operating lease right of use assets",
            "operating lease right of use asset",
            "right of use assets",
            "使用权资产",
        ),
    ),
    (
        "goodwill",
        (
            "goodwill",
            "商誉",
        ),
    ),
    (
        "intangible_assets",
        (
            "intangible assets",
            "intangible assets net",
            "intangible assets net excluding goodwill",
            "无形资产",
            "无形资产净额",
        ),
    ),
    (
        "total_assets",
        (
            "total assets",
            "assets",
            "资产总计",
            "总资产",
        ),
    ),
    (
        "accounts_payable",
        (
            "accounts payable",
            "accounts payable current",
            "trade payables",
            "应付账款",
        ),
    ),
    (
        "accrued_expenses",
        (
            "accrued expenses and other current liabilities",
            "accrued liabilities",
            "accrued expenses",
            "应付费用及其他流动负债",
            "预提费用及其他流动负债",
        ),
    ),
    (
        "deferred_revenue",
        (
            "deferred revenue",
            "unearned revenue",
            "contract liabilities",
            "递延收入",
            "合同负债",
        ),
    ),
    (
        "short_term_debt",
        (
            "short term debt",
            "short term borrowings",
            "current portion of long term debt",
            "短期借款",
            "短期债务",
        ),
    ),
    (
        "total_current_liabilities",
        (
            "total current liabilities",
            "current liabilities",
            "流动负债合计",
        ),
    ),
    (
        "long_term_debt",
        (
            "long term debt",
            "long term borrowings",
            "non current borrowings",
            "长期借款",
            "长期债务",
        ),
    ),
    (
        "total_liabilities",
        (
            "total liabilities",
            "liabilities",
            "负债合计",
            "总负债",
        ),
    ),
    (
        "retained_earnings",
        (
            "retained earnings",
            "accumulated deficit",
            "retained earnings accumulated deficit",
            "未分配利润",
            "累计亏损",
        ),
    ),
    (
        "additional_paid_in_capital",
        (
            "additional paid in capital",
            "paid in capital",
            "资本公积",
        ),
    ),
    (
        "total_equity",
        (
            "total stockholders equity",
            "total shareholders equity",
            "total equity",
            "shareholders equity",
            "stockholders equity",
            "owners equity",
            "所有者权益合计",
            "股东权益合计",
            "净资产",
            "总权益",
        ),
    ),
    (
        "total_liabilities_and_equity",
        (
            "total liabilities and stockholders equity",
            "total liabilities and shareholders equity",
            "total liabilities and equity",
            "liabilities and stockholders equity",
            "负债和所有者权益总计",
            "负债及股东权益总计",
        ),
    ),
    # Cash Flow Statement
    (
        "operating_cash_flow",
        (
            "operating cash flow",
            "net cash provided by operating activities",
            "net cash provided by used in operating activities",
            "cash flows from operating activities",
            "cash provided by operating activities",
            "ocf",
            "经营活动产生的现金流量净额",
            "经营性现金流净额",
            "经营现金流",
        ),
    ),
    (
        "capex",
        (
            "capital expenditures",
            "capex",
            "purchases of property and equipment",
            "purchase of property and equipment",
            "payments to acquire property plant and equipment",
            "additions to property and equipment",
            "购建固定资产无形资产和其他长期资产支付的现金",
            "资本开支",
            "资本性支出",
        ),
    ),
    (
        "investing_cash_flow",
        (
            "investing cash flow",
            "net cash used in investing activities",
            "net cash provided by used in investing activities",
            "cash flows from investing activities",
            "投资活动产生的现金流量净额",
            "投资现金流",
        ),
    ),
    (
        "financing_cash_flow",
        (
            "financing cash flow",
            "net cash provided by financing activities",
            "net cash used in financing activities",
            "net cash provided by used in financing activities",
            "cash flows from financing activities",
            "筹资活动产生的现金流量净额",
            "融资现金流",
        ),
    ),
    (
        "free_cash_flow",
        (
            "free cash flow",
            "fcf",
            "自由现金流",
        ),
    ),
    (
        "share_repurchases",
        (
            "repurchases of common stock",
            "share repurchases",
            "repurchase of ordinary shares",
            "treasury stock repurchases",
            "股票回购",
            "股份回购",
        ),
    ),
    (
        "fx_effect_cash",
        (
            "effect of exchange rate changes on cash",
            "foreign currency effect on cash",
            "汇率变动对现金的影响",
        ),
    ),
)

_LABEL_STOPWORDS = frozenset(
    {
        "of",
        "the",
        "and",
        "in",
        "for",
        "to",
        "from",
        "by",
        "on",
        "at",
        "with",
        "as",
        "a",
        "an",
        "used",
        "provided",
        "shown",
        "separately",
        "below",
        "exclusive",
        "including",
        "excluding",
    }
)

_NON_GAAP_CUE_RE = re.compile(
    r"(?:\bnon[\s-]*gaap\b|\badjusted\b|\badj\.?\b|\bexcluding\b|\bex[\s-]+sbc\b|经调整|调整后|非公认)",
    re.IGNORECASE,
)

_SECTION_PREFIX_RE = re.compile(
    r"^(?:costs?\s+and\s+expenses|operating\s+expenses|assets|current\s+assets|non[\s-]*current\s+assets"
    r"|liabilities|current\s+liabilities|non[\s-]*current\s+liabilities|stockholders'?\s+equity"
    r"|shareholders'?\s+equity|operating\s+activities|investing\s+activities|financing\s+activities)\s*[-–—:]\s*",
    re.IGNORECASE,
)

_UNIT_PAREN_STRIP_RE = re.compile(
    r"\(\s*(?:in\s+)?(?:us\$|usd|rmb|cny|hkd|eur|gbp|\$|¥)?\s*"
    r"(?:billions?|millions?|thousands?|shares?|ads|per\s+share|per\s+ads|mm|mn|bn|'000|"
    r"百万|千万|亿元|万元|千元|元|美元|人民币|港元|每股|百万股|千股|万股)[^)]*\)",
    re.IGNORECASE,
)

_FOOTNOTE_PAREN_RE = re.compile(r"(?:\(\d+\)|\[\d+\])+")
_ATTRIBUTABLE_ENTITY_RE = re.compile(
    r"\battributable\s+to\b[^,;()]*?\b(common\s+stockholders|ordinary\s+shareholders|stockholders|shareholders)\b",
    re.IGNORECASE,
)
_ATTRIBUTABLE_CORP_RE = re.compile(
    r"\battributable\s+to\b\s+(?!non[\s-]*controlling|redeemable|minority)[A-Za-z0-9,.\s&'-]+(?:inc\.?|corp\.?|corporation|ltd\.?|limited|plc|co\.?|holdings?|technologies|group)\b\.?",
    re.IGNORECASE,
)
_EXCL_DA_CLAUSE_RE = re.compile(
    r",?\s*(?:\(\s*)?exclusive\s+of\s+depreciation(?:\s*,?\s*depletion)?\s+and\s+amortization(?:\s+shown\s+separately\s+below)?(?:\s*\))?",
    re.IGNORECASE,
)
_ALLOWANCE_CLAUSE_RE = re.compile(r",?\s*net\s+of\s+allowance\s+of\b.*$", re.IGNORECASE)


def _camel_to_words(text: str) -> str:
    """Split an XBRL concept name like ``us-gaap:ResearchAndDevelopmentExpense`` into space-separated words."""
    s = str(text or "").strip()
    if ":" in s:
        s = s.split(":", 1)[1]
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s)
    return s.replace("_", " ").strip()


def _normalize_label_for_match(label: str, *, strip_gaap_prefix: bool = False) -> str:
    """Normalize a financial line-item label into a canonical matching string."""
    s = _clean_ws(_unescape_md(str(label or "")))
    if not s:
        return ""
    s = s.replace("\u2019", "'").replace("\u2018", "'").replace("\u2014", "-").replace("\u2013", "-")
    # Strip multi-column pipe join prefixes if identical or leading hierarchy markers
    if " | " in s:
        parts = [p.strip() for p in s.split("|") if p.strip()]
        if len(parts) >= 2:
            s = parts[-1] if len(parts[-1]) >= 3 else " ".join(parts)
    s = _FOOTNOTE_PAREN_RE.sub("", s)
    s = _UNIT_PAREN_STRIP_RE.sub("", s)
    s = _SECTION_PREFIX_RE.sub("", s)
    s = _EXCL_DA_CLAUSE_RE.sub("", s)
    s = _ALLOWANCE_CLAUSE_RE.sub(", net", s)
    s = _ATTRIBUTABLE_ENTITY_RE.sub(r"attributable to \1", s)
    if "non-controlling" not in s.lower() and "noncontrolling" not in s.lower():
        s = _ATTRIBUTABLE_CORP_RE.sub("attributable to shareholders", s)
    # Strip leading bullets / "Less:" / "Add:"
    s = re.sub(r"^(?:[-+•·]\s*)+", "", s)
    s = re.sub(r"^(?:less|add)\s*:\s*", "", s, flags=re.IGNORECASE)
    if strip_gaap_prefix:
        s = re.sub(r"^gaap\s+", "", s, flags=re.IGNORECASE)
    s = s.lower()
    # Keep alphanumerics, CJK characters, '&', '%', and spaces
    s = re.sub(r"[^a-z0-9\u4e00-\u9fff&%\s]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _build_synonym_lookup() -> dict[str, str]:
    lookup: dict[str, str] = {}
    for canonical, aliases in _GENERIC_SYNONYM_GROUPS:
        for alias in aliases:
            norm = _normalize_label_for_match(alias, strip_gaap_prefix=False)
            if norm:
                lookup[norm] = canonical
    return lookup


_SYNONYM_LOOKUP: dict[str, str] = _build_synonym_lookup()


def _canonical_synonym_key(label: str, *, strip_gaap_prefix: bool = False) -> str | None:
    norm = _normalize_label_for_match(label, strip_gaap_prefix=strip_gaap_prefix)
    if not norm:
        return None
    if norm in _SYNONYM_LOOKUP:
        return _SYNONYM_LOOKUP[norm]
    # Also check with '&' expanded to 'and'
    if "&" in norm:
        alt = re.sub(r"\s*&\s*", " and ", norm)
        alt = re.sub(r"\s+", " ", alt).strip()
        if alt in _SYNONYM_LOOKUP:
            return _SYNONYM_LOOKUP[alt]
    return None


def _label_tokens(norm: str) -> set[str]:
    raw_toks = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", norm)
    out: set[str] = set()
    for t in raw_toks:
        if t in _LABEL_STOPWORDS:
            continue
        if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]
        out.add(t)
    return out


def _label_similarity(model_label: str, cand_labels: list[str], concept: str | None = None) -> float:
    """Return similarity score in ``[0.0, 1.0]`` between a model row label and a disclosure candidate."""
    m_is_nongaap = bool(_NON_GAAP_CUE_RE.search(model_label or ""))
    m_norm = _normalize_label_for_match(model_label, strip_gaap_prefix=not m_is_nongaap)
    if not m_norm:
        return 0.0
    m_canon = _canonical_synonym_key(model_label, strip_gaap_prefix=not m_is_nongaap)
    m_toks = _label_tokens(m_norm)

    targets = list(cand_labels)
    if concept:
        targets.append(_camel_to_words(concept))

    best = 0.0
    for tgt in targets:
        if not tgt:
            continue
        t_is_nongaap = bool(_NON_GAAP_CUE_RE.search(tgt))
        # Guard: GAAP model line should not match a Non-GAAP/Adjusted disclosure line (and vice versa)
        if m_is_nongaap != t_is_nongaap:
            continue
        t_norm = _normalize_label_for_match(tgt, strip_gaap_prefix=not t_is_nongaap)
        if not t_norm:
            continue
        if m_norm == t_norm:
            return 1.0
        t_canon = _canonical_synonym_key(tgt, strip_gaap_prefix=not t_is_nongaap)
        if m_canon is not None and t_canon is not None:
            if m_canon == t_canon:
                best = max(best, 0.95)
                continue
            # Parent vs consolidated net income: close but distinct (0.80 so exact match beats it)
            if {m_canon, t_canon} == {"net_income_parent", "net_income_consolidated"}:
                best = max(best, 0.80)
                continue
        t_toks = _label_tokens(t_norm)
        if m_toks and t_toks:
            inter = len(m_toks & t_toks)
            union = len(m_toks | t_toks)
            if inter > 0 and union > 0:
                jacc = inter / union
                # Boost containment when all meaningful tokens of the shorter label appear in the longer
                contain = inter / min(len(m_toks), len(t_toks))
                score = 0.7 * jacc + 0.3 * contain if len(min(m_toks, t_toks, key=len)) >= 2 else jacc
                best = max(best, min(0.89, score))
    return round(best, 4)


def _col_period_range(
    col_meta: dict[str, Any],
    fye_month: int,
) -> tuple[date, date, str] | None:
    """Return ``(start_date, end_date, duration_span)`` for an annual or quarter model column."""
    kind = col_meta.get("kind")
    yr_raw = col_meta.get("year")
    if yr_raw is None:
        return None
    try:
        yr = int(yr_raw)
    except (TypeError, ValueError):
        return None
    if kind == "annual":
        end_d = _month_last_day(yr, fye_month)
        start_d = _start_date_for_span(end_d, 12)
        return start_d, end_d, "12M"
    if kind == "quarter":
        q_raw = col_meta.get("quarter")
        if q_raw is None:
            return None
        try:
            q = int(q_raw)
        except (TypeError, ValueError):
            return None
        if not (1 <= q <= 4):
            return None
        end_m_raw = col_meta.get("end_month")
        if end_m_raw is not None:
            end_d = _month_last_day(yr, int(end_m_raw))
        elif bool(col_meta.get("is_fiscal_labeled")):
            total_m = yr * 12 + (fye_month - 1) - (4 - q) * 3
            end_d = _month_last_day(total_m // 12, total_m % 12 + 1)
        else:
            end_d = _month_last_day(yr, q * 3)
        start_d = _start_date_for_span(end_d, 3)
        return start_d, end_d, "3M"
    return None


def _period_matches(
    col_ptype: str,
    col_start: date | None,
    col_end: date,
    col_span: str,
    fact_period: dict[str, Any],
) -> bool:
    """Check whether a snapshot fact period matches a model column period by start/end date (±6d)."""
    if fact_period.get("type") != col_ptype or fact_period.get("span") != col_span:
        return False
    f_end = _parse_iso_date(fact_period.get("end"))
    if f_end is None or abs((f_end - col_end).days) > 6:
        return False
    if col_ptype == "duration":
        if col_start is None:
            return False
        f_start = _parse_iso_date(fact_period.get("start"))
        if f_start is None or abs((f_start - col_start).days) > 6:
            return False
    return True


def _load_snapshots(
    *,
    workspace_dir: Path,
    ticker: str,
    snapshots_args: list[str] | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Load one or more ``*.snapshot.json`` files from paths/directories."""
    warnings: list[str] = []
    paths: list[Path] = []
    if snapshots_args:
        for raw_arg in snapshots_args:
            p = Path(raw_arg).expanduser()
            if not p.is_absolute():
                p_ws = (workspace_dir / p).resolve()
                p = p_ws if p_ws.exists() else p.resolve()
            else:
                p = p.resolve()
            if p.is_dir():
                paths.extend(sorted(p.glob("*.snapshot.json"), key=lambda x: x.name))
            elif p.is_file():
                paths.append(p)
            else:
                warnings.append(f"snapshot path not found: {raw_arg}")
    else:
        safe_ticker = re.sub(r"[^A-Za-z0-9._-]", "_", ticker.strip().upper())
        default_dir = workspace_dir / "data" / "actuals" / safe_ticker
        if default_dir.is_dir():
            paths.extend(sorted(default_dir.glob("*.snapshot.json"), key=lambda x: x.name))

    seen: set[Path] = set()
    uniq_paths: list[Path] = []
    for p in paths:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            uniq_paths.append(rp)

    loaded: list[dict[str, Any]] = []
    for p in uniq_paths:
        try:
            data = _load_json_file(p)
        except Exception as exc:
            warnings.append(f"{_rel_workspace_path(p, workspace_dir)}: failed to parse snapshot JSON ({exc})")
            continue
        if not isinstance(data, dict) or not isinstance(data.get("facts"), list):
            warnings.append(f"{_rel_workspace_path(p, workspace_dir)}: invalid snapshot structure")
            continue
        want_tk = str(ticker or "").strip().upper()
        snap_tk = str(data.get("ticker") or "").strip().upper()
        if want_tk and snap_tk and snap_tk != want_tk:
            warnings.append(
                f"{_rel_workspace_path(p, workspace_dir)}: 快照归属 ticker={snap_tk} 与目标 --ticker={want_tk} 不一致，已跳过"
            )
            continue
        max_end = ""
        for fact in data.get("facts") or []:
            if isinstance(fact, dict):
                ep = str((fact.get("period") or {}).get("end") or "")
                if ep > max_end:
                    max_end = ep
        loaded.append(
            {
                "path": p,
                "rel_path": _rel_workspace_path(p, workspace_dir),
                "max_end": max_end,
                "period": str(data.get("period") or p.stem),
                "data": data,
            }
        )

    loaded.sort(key=lambda item: (item["max_end"], item["period"], item["path"].name))
    return loaded, warnings


_STMT_PRIORITY: dict[str, int] = {
    "income": 0,
    "balance": 0,
    "cash": 0,
    "segment": 1,
    "operating": 2,
    "non_gaap": 3,
    "other": 4,
}


def _series_period_key(fp: dict[str, Any]) -> tuple[str, str | None, str, str]:
    return (
        str(fp.get("type") or ""),
        str(fp.get("start")) if fp.get("type") == "duration" and fp.get("start") else None,
        str(fp.get("end") or ""),
        str(fp.get("span") or ""),
    )


def _abs_values_close(a: float, b: float, value_kind: str) -> bool:
    if value_kind == "per_share":
        tol = max(abs(a) * 0.005, abs(b) * 0.005, 0.01)
    elif value_kind == "percent":
        tol = max(abs(a) * 0.005, abs(b) * 0.005, 0.005)
    else:
        tol = max(abs(a) * 0.005, abs(b) * 0.005, 1e-6)
    return abs(abs(a) - abs(b)) <= tol


def _assign_snapshot_table_indices(
    facts: list[dict[str, Any]],
    sources_by_id: dict[str, dict[str, Any]],
) -> list[int | None]:
    """Assign a 1-based per-title table ordinal ONLY when multiple tables share a title in the same file.

    Tables whose title is unique within their source file receive ``None`` so inserting an unrelated table
    earlier in a later filing does not invalidate ``source_file + table`` identification.
    """
    raw_refs: list[tuple[str, str, int] | None] = []
    # source_id -> [last_table_name, last_row_num, seen_obs_sigs]
    state: dict[str, list[Any]] = {}
    # (source_id, table_name) -> count of distinct table blocks with this title
    title_block_counts: dict[tuple[str, str], int] = defaultdict(int)
    for fact in facts:
        if not isinstance(fact, dict):
            raw_refs.append(None)
            continue
        src_id = str(fact.get("source_id") or "")
        src_meta = sources_by_id.get(src_id, {})
        src_kind = str(src_meta.get("kind") or ("xbrl" if fact.get("concept") else "table"))
        if src_kind == "xbrl" and fact.get("concept"):
            raw_refs.append(None)
            continue
        loc = fact.get("locator") if isinstance(fact.get("locator"), dict) else {}
        tbl_name = str(loc.get("table") or "")
        row_raw = loc.get("row")
        row_num = int(row_raw) if isinstance(row_raw, int) and not isinstance(row_raw, bool) else None
        fp = fact.get("period") if isinstance(fact.get("period"), dict) else {}
        obs_sig = (
            _normalize_label_for_match(str(fact.get("label") or "")),
            fp.get("type"),
            fp.get("start"),
            fp.get("end"),
            fp.get("span"),
            fact.get("currency"),
            fact.get("value_kind"),
            fact.get("dimension"),
        )
        st = state.get(src_id)
        if st is None:
            title_block_counts[(src_id, tbl_name)] += 1
            st = [tbl_name, row_num, {obs_sig}]
            state[src_id] = st
        else:
            last_tbl, last_row, seen_sigs = st
            is_new_table = (
                tbl_name != last_tbl
                or (row_num is not None and last_row is not None and row_num < last_row)
                or (obs_sig in seen_sigs)
            )
            if is_new_table:
                title_block_counts[(src_id, tbl_name)] += 1
                seen_sigs = {obs_sig}
            else:
                seen_sigs.add(obs_sig)
            st[0] = tbl_name
            st[1] = row_num
            st[2] = seen_sigs
        raw_refs.append((src_id, tbl_name, title_block_counts[(src_id, tbl_name)]))

    out: list[int | None] = []
    for ref in raw_refs:
        if ref is None:
            out.append(None)
            continue
        src_id, tbl_name, occ_num = ref
        out.append(occ_num if title_block_counts[(src_id, tbl_name)] > 1 else None)
    return out


def _build_logical_candidates(loaded_snapshots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate snapshot facts into atomic source series, then merge equivalent cross-source metrics."""
    # Pass 0: For any source_id whose monetary facts have currency=None (e.g. 20-F statement tables
    # without companion company_facts), infer its currency when >=2 distinct labels uniquely match
    # explicit-currency facts in the same snapshots on identical periods within 0.5%.
    explicit_by_pl: dict[tuple[tuple[str, str | None, str, str], str], list[tuple[str, float]]] = defaultdict(list)
    missing_ccy_by_src: dict[str, list[tuple[tuple[str, str | None, str, str], str, float]]] = defaultdict(list)
    for snap_wrap in loaded_snapshots:
        for fact in snap_wrap["data"].get("facts") or []:
            if not isinstance(fact, dict) or fact.get("dimension") is not None:
                continue
            vkind = str(fact.get("value_kind") or "money")
            if vkind != "money":
                continue
            val = _normalize_number(fact.get("value"))
            sc = _normalize_number(fact.get("unit_scale"))
            fp = fact.get("period")
            if val is None or sc is None or sc <= 0 or not isinstance(fp, dict) or not fp.get("end"):
                continue
            pkey = _series_period_key(fp)
            nlbl = _normalize_label_for_match(str(fact.get("label") or ""), strip_gaap_prefix=True)
            if not nlbl:
                continue
            base_v = float(val) * float(sc)
            ccy_raw = str(fact.get("currency")).strip().upper() if fact.get("currency") else None
            if ccy_raw:
                explicit_by_pl[(pkey, nlbl)].append((ccy_raw, base_v))
            else:
                src_id = str(fact.get("source_id") or "")
                if src_id:
                    missing_ccy_by_src[src_id].append((pkey, nlbl, base_v))

    inferred_src_currency: dict[str, str] = {}
    for src_id, items in missing_ccy_by_src.items():
        ccy_labels: dict[str, set[str]] = defaultdict(set)
        for pkey, nlbl, base_v in items:
            for ccy_cand, exp_v in explicit_by_pl.get((pkey, nlbl), ()):
                if _abs_values_close(base_v, exp_v, "money"):
                    ccy_labels[ccy_cand].add(nlbl)
        qual = [ccy for ccy, lbls in ccy_labels.items() if len(lbls) >= 2]
        if len(qual) == 1:
            inferred_src_currency[src_id] = qual[0]

    atomic_map: dict[tuple[Any, ...], dict[str, Any]] = {}
    latest_snap_idx = len(loaded_snapshots) - 1

    for snap_idx, snap_wrap in enumerate(loaded_snapshots):
        sdata = snap_wrap["data"]
        sources_by_id = {
            str(s.get("source_id")): s
            for s in (sdata.get("sources") or [])
            if isinstance(s, dict) and s.get("source_id")
        }
        snap_facts = sdata.get("facts") or []
        fact_table_indices = _assign_snapshot_table_indices(snap_facts, sources_by_id)
        for fact_pos, fact in enumerate(snap_facts):
            if not isinstance(fact, dict):
                continue
            val = _normalize_number(fact.get("value"))
            scale = _normalize_number(fact.get("unit_scale"))
            if val is None or scale is None or scale <= 0:
                continue
            fp = fact.get("period")
            if not isinstance(fp, dict) or not fp.get("end") or not fp.get("span"):
                continue
            src_id = str(fact.get("source_id") or "")
            src_meta = sources_by_id.get(src_id, {})
            src_kind = str(src_meta.get("kind") or ("xbrl" if fact.get("concept") else "table"))
            concept = str(fact.get("concept") or "").strip() or None
            label = str(fact.get("label") or "").strip()
            statement = str(fact.get("statement") or "other").strip() or "other"
            dimension = str(fact.get("dimension")).strip() if fact.get("dimension") is not None else None
            if dimension == "":
                dimension = None
            value_kind = str(fact.get("value_kind") or "money")
            currency = str(fact.get("currency")).strip().upper() if fact.get("currency") else None
            if currency is None and value_kind in ("money", "per_share") and src_id in inferred_src_currency:
                currency = inferred_src_currency[src_id]
            doc_type = src_meta.get("document_type")
            src_path_raw = str(src_meta.get("path") or "").strip()
            source_file = Path(src_path_raw).name if src_path_raw else (src_id or None)
            table_name = (fact.get("locator") or {}).get("table")
            table_index = fact_table_indices[fact_pos]
            base_val = float(val) * float(scale)

            if src_kind == "xbrl" and concept:
                akey: tuple[Any, ...] = ("xbrl", concept, dimension, value_kind, currency)
                src_ref: dict[str, Any] = {"kind": "xbrl", "concept": concept}
                if dimension is not None:
                    src_ref["dimension"] = dimension
            else:
                norm_tbl_lbl = _normalize_label_for_match(label)
                akey = (
                    "table",
                    source_file,
                    doc_type,
                    statement,
                    str(table_name or ""),
                    table_index,
                    norm_tbl_lbl,
                    dimension,
                    value_kind,
                    currency,
                )
                src_ref = {
                    "kind": "table",
                    "source_file": source_file,
                    "document_type": doc_type,
                    "table": table_name,
                    "statement": statement,
                    "label": label,
                    "dimension": dimension,
                }
                if table_index is not None:
                    src_ref["table_index"] = table_index

            entry = atomic_map.get(akey)
            if entry is None:
                entry = {
                    "kind": "xbrl" if (src_kind == "xbrl" and concept) else "table",
                    "concept": concept if src_kind == "xbrl" else None,
                    "table_name": table_name,
                    "statement": statement,
                    "statements": {statement},
                    "dimension": dimension,
                    "dimension_norm": _normalize_label_for_match(dimension) if dimension else None,
                    "value_kind": value_kind,
                    "currency": currency,
                    "labels": [],
                    "source_ref": src_ref,
                    "facts_by_period": {},
                    "in_latest_snapshot": False,
                    "is_nongaap": bool(statement == "non_gaap" or _NON_GAAP_CUE_RE.search(label)),
                }
                atomic_map[akey] = entry
            if label and label not in entry["labels"]:
                entry["labels"].append(label)
            entry["statements"].add(statement)
            if _STMT_PRIORITY.get(statement, 9) < _STMT_PRIORITY.get(entry["statement"], 9):
                entry["statement"] = statement
            if snap_idx == latest_snap_idx:
                entry["in_latest_snapshot"] = True

            pkey = _series_period_key(fp)
            obs = {
                "period": fp,
                "base_value": base_val,
                "raw_value": float(val),
                "unit_scale": float(scale),
                "source_id": src_id,
                "derived": bool(fact.get("derived", False)),
                "restated": bool(fact.get("restated", False)),
                "snapshot_idx": snap_idx,
            }
            prev_obs = entry["facts_by_period"].get(pkey)
            if prev_obs is None:
                entry["facts_by_period"][pkey] = obs
            else:
                # Prefer newer snapshot, then non-derived over derived
                if obs["snapshot_idx"] > prev_obs["snapshot_idx"] or (
                    obs["snapshot_idx"] == prev_obs["snapshot_idx"]
                    and prev_obs["derived"]
                    and not obs["derived"]
                ):
                    entry["facts_by_period"][pkey] = obs

    # Sort atomic series deterministically: XBRL first, then primary statement tables, then others
    atomic_list = sorted(
        atomic_map.values(),
        key=lambda e: (
            0 if e["kind"] == "xbrl" else 1,
            _STMT_PRIORITY.get(e["statement"], 9),
            e["concept"] or "",
            e["labels"][0] if e["labels"] else "",
            str(e["table_name"] or ""),
        ),
    )

    def _entry_core_norms(e: dict[str, Any]) -> tuple[set[str], set[str]]:
        norms: set[str] = set()
        canons: set[str] = set()
        for lb in e["labels"]:
            n = _normalize_label_for_match(lb, strip_gaap_prefix=True)
            if n:
                norms.add(n)
            c = _canonical_synonym_key(lb, strip_gaap_prefix=True)
            if c:
                canons.add(c)
        if e["concept"]:
            cw = _camel_to_words(e["concept"])
            c = _canonical_synonym_key(cw, strip_gaap_prefix=True)
            if c:
                canons.add(c)
        return norms, canons

    for e in atomic_list:
        e["_norms"], e["_canons"] = _entry_core_norms(e)

    def _stmt_group(stmt: str) -> str:
        if stmt == "balance":
            return "balance"
        if stmt == "cash":
            return "cash"
        if stmt == "segment":
            return "segment"
        return "income_like"

    def _can_merge(group: dict[str, Any], cand: dict[str, Any]) -> bool:
        if group["value_kind"] != cand["value_kind"]:
            return False
        if group["currency"] != cand["currency"]:
            return False
        if group["dimension_norm"] != cand["dimension_norm"]:
            return False
        # Never merge two distinct XBRL concepts
        if cand["kind"] == "xbrl" and group["xbrl_concepts"] and cand["concept"] not in group["xbrl_concepts"]:
            return False
        # Keep balance sheet separate from duration statements
        g_ptypes = {pk[0] for pk in group["facts_by_period"]}
        c_ptypes = {pk[0] for pk in cand["facts_by_period"]}
        if g_ptypes and c_ptypes and g_ptypes.isdisjoint(c_ptypes):
            return False
        if ("balance" in group["statements"]) != ("balance" in cand["statements"]):
            if not (group["statements"] <= {"balance", "other"} and cand["statements"] <= {"balance", "other"}):
                return False
        # Do not mix GAAP and Non-GAAP lines (e.g. Adjusted / excluding SBC vs GAAP)
        if group["is_nongaap"] != cand["is_nongaap"]:
            # Exception: a GAAP line printed inside a Non-GAAP reconciliation table (e.g. "GAAP cost of revenue")
            # has explicit "gaap " prefix without "non-gaap"/"adjusted"/"excluding"
            def _is_explicit_gaap_in_recon(item: dict[str, Any]) -> bool:
                return any(
                    re.match(r"^(?:less|add)?\s*:?\s*gaap\b", lb.strip(), re.IGNORECASE)
                    and not _NON_GAAP_CUE_RE.search(lb)
                    for lb in item["labels"]
                )

            if not (
                (not group["is_nongaap"] and _is_explicit_gaap_in_recon(cand))
                or (not cand["is_nongaap"] and _is_explicit_gaap_in_recon(group))
            ):
                return False

        # Label / synonym compatibility
        exact_norm_overlap = bool(group["_norms"] & cand["_norms"])
        canon_overlap = bool(group["_canons"] & cand["_canons"])
        if not (exact_norm_overlap or canon_overlap):
            return False

        # Overlapping period value consistency check
        overlap_keys = set(group["facts_by_period"].keys()) & set(cand["facts_by_period"].keys())
        if overlap_keys:
            for pk in overlap_keys:
                v1 = group["facts_by_period"][pk]["base_value"]
                v2 = cand["facts_by_period"][pk]["base_value"]
                if not _abs_values_close(v1, v2, group["value_kind"]):
                    return False
            # Also ensure cash vs income do not merge unless same statement group (e.g. Net income in CF vs IS)
            if _stmt_group(group["statement"]) != _stmt_group(cand["statement"]):
                if "other" not in (group["statement"], cand["statement"]) and "operating" not in (
                    group["statement"],
                    cand["statement"],
                ):
                    return False
            return True

        # Disjoint periods: ONLY merge when normalized labels are strictly identical (`exact_norm_overlap`).
        # Never stitch a subtotal/combined line with a component line (even if in the same synonym group).
        if group["is_nongaap"] != cand["is_nongaap"]:
            return False
        if not exact_norm_overlap:
            return False
        if _stmt_group(group["statement"]) != _stmt_group(cand["statement"]):
            if not (
                {group["statement"], cand["statement"]} <= {"income", "operating", "other"}
                or {group["statement"], cand["statement"]} <= {"cash", "operating", "other"}
                or {group["statement"], cand["statement"]} <= {"balance", "other"}
            ):
                return False
        return True

    groups: list[dict[str, Any]] = []
    for entry in atomic_list:
        merged = False
        for grp in groups:
            if _can_merge(grp, entry):
                if entry["concept"]:
                    grp["xbrl_concepts"].add(entry["concept"])
                for lb in entry["labels"]:
                    if lb not in grp["labels"]:
                        grp["labels"].append(lb)
                grp["statements"].update(entry["statements"])
                if _STMT_PRIORITY.get(entry["statement"], 9) < _STMT_PRIORITY.get(grp["statement"], 9):
                    grp["statement"] = entry["statement"]
                grp["_norms"].update(entry["_norms"])
                grp["_canons"].update(entry["_canons"])
                grp["in_latest_snapshot"] = grp["in_latest_snapshot"] or entry["in_latest_snapshot"]

                # Record source_ref (deduplicated)
                sref = entry["source_ref"]
                if sref not in grp["sources"]:
                    grp["sources"].append(sref)
                # Merge period observations (prefer higher-priority existing source when same snapshot_idx)
                for pk, obs in entry["facts_by_period"].items():
                    prev = grp["facts_by_period"].get(pk)
                    if prev is None or obs["snapshot_idx"] > prev["snapshot_idx"] or (
                        obs["snapshot_idx"] == prev["snapshot_idx"] and prev["derived"] and not obs["derived"]
                    ):
                        grp["facts_by_period"][pk] = obs
                merged = True
                break
        if not merged:
            groups.append(
                {
                    "statement": entry["statement"],
                    "statements": set(entry["statements"]),
                    "dimension": entry["dimension"],
                    "dimension_norm": entry["dimension_norm"],
                    "value_kind": entry["value_kind"],
                    "currency": entry["currency"],
                    "labels": list(entry["labels"]),
                    "xbrl_concepts": {entry["concept"]} if entry["concept"] else set(),
                    "sources": [entry["source_ref"]],
                    "facts_by_period": dict(entry["facts_by_period"]),
                    "in_latest_snapshot": entry["in_latest_snapshot"],
                    "is_nongaap": entry["is_nongaap"],
                    "_norms": set(entry["_norms"]),
                    "_canons": set(entry["_canons"]),
                }
            )

    # Trim redundant secondary table sources in each group while preserving XBRL + primary statement table
    for idx, grp in enumerate(groups):
        grp["cand_id"] = f"c{idx + 1:04d}"
        grp["primary_label"] = grp["labels"][0] if grp["labels"] else (sorted(grp["xbrl_concepts"])[0] if grp["xbrl_concepts"] else "")
        # Order sources: XBRL first, then primary statement tables, then secondary tables
        def _src_sort_key(s: dict[str, Any]) -> tuple[int, int, str, str]:
            if s.get("kind") == "xbrl":
                return (0, 0, str(s.get("concept") or ""), "")
            return (1, _STMT_PRIORITY.get(str(s.get("statement") or "other"), 9), str(s.get("statement") or ""), str(s.get("label") or ""))

        ordered_srcs = sorted(grp["sources"], key=_src_sort_key)
        dedup_srcs: list[dict[str, Any]] = []
        seen_sk: set[tuple[Any, ...]] = set()
        for s in ordered_srcs:
            if s.get("kind") == "xbrl":
                sk: tuple[Any, ...] = ("xbrl", s.get("concept"), s.get("dimension"))
            else:
                sk = (
                    "table",
                    s.get("source_file"),
                    s.get("document_type"),
                    s.get("table"),
                    s.get("table_index"),
                    s.get("statement"),
                    _normalize_label_for_match(str(s.get("label") or "")),
                    s.get("dimension"),
                )
            if sk not in seen_sk:
                seen_sk.add(sk)
                dedup_srcs.append(s)
        # Keep XBRL + primary statement table(s); include at most 1 secondary table fallback if helpful
        xbrl_s = [s for s in dedup_srcs if s.get("kind") == "xbrl"]
        prim_s = [s for s in dedup_srcs if s.get("kind") == "table" and s.get("statement") in ("income", "balance", "cash")]
        sec_s = [s for s in dedup_srcs if s.get("kind") == "table" and s.get("statement") not in ("income", "balance", "cash")]
        grp["sources"] = xbrl_s + prim_s + (sec_s[:1] if (not prim_s or len(grp["facts_by_period"]) > 2) else [])
        grp["all_sources"] = dedup_srcs

    return groups


def _select_model_sheets(fingerprint: dict[str, Any], ticker: str) -> list[str]:
    """Return ordered list of financial-model worksheets to map from ``fingerprint``."""
    sheets_fp = fingerprint.get("sheets") or {}
    if not isinstance(sheets_fp, dict):
        return []
    tk = str(ticker or "").strip().upper()
    naming_mode = str(fingerprint.get("naming_mode") or "single_company")
    order_entries = fingerprint.get("sheet_order") or []
    ordered_names = [str(e.get("name")) for e in order_entries if isinstance(e, dict) and e.get("name") in sheets_fp]
    for sname in sheets_fp:
        if sname not in ordered_names:
            ordered_names.append(sname)

    skip_names = {
        "readme",
        "readme & changelog",
        "readme and changelog",
        "changelog",
        "change log",
        "vs consensus",
        "consensus",
        "street vs house",
        "checks",
        "cover",
        "toc",
        "index",
        "变更记录",
        "版本记录",
    }

    selected: list[str] = []
    for sname in ordered_names:
        low = sname.strip().lower()
        if sname.endswith(">>") or low in skip_names or "consensus" in low or "一致预期" in low:
            continue
        sh_data = sheets_fp.get(sname)
        if not isinstance(sh_data, dict):
            continue
        if naming_mode == "sector_workbook" and tk:
            ctag = sh_data.get("company_tag")
            if ctag is not None and str(ctag).strip().upper() != tk:
                continue
        p_axis = sh_data.get("period_axis") or {}
        cols = p_axis.get("columns") or {}
        has_period_cols = any(
            isinstance(cm, dict) and cm.get("kind") in ("annual", "quarter")
            for cm in cols.values()
        )
        lim = sh_data.get("line_item_map") or {}
        if has_period_cols and isinstance(lim, dict) and lim:
            selected.append(sname)
    return selected


def _is_vertical_subtotal_formula(expr: str | None) -> bool:
    """Return True if ``expr`` aggregates multiple rows in the same column (subtotal/total formula)."""
    if not expr or not isinstance(expr, str) or not expr.startswith("="):
        return False
    up = re.sub(r'"(?:""|[^"])*"', "", expr).upper()
    if re.search(r"(?:SUM|SUBTOTAL)\s*\(\s*\$?([A-Z]{1,3})\$?\d+\s*:\s*\$?\1\$?\d+\s*\)", up):
        return True
    refs = re.findall(r"\$?([A-Z]{1,3})\$?(\d+)", up)
    if len(refs) >= 2:
        cols = {c for c, _ in refs}
        rows = {r for _, r in refs}
        if len(cols) == 1 and len(rows) >= 2 and any(op in up for op in ("+", "-", "/")):
            return True
    return False


def _classify_model_row_role(
    row_meta: dict[str, Any],
    row_num: int,
    actual_cols: list[dict[str, Any]],
    cells: dict[str, Any],
) -> str:
    """Classify row as ``'fill'`` or ``'check'`` using fingerprint ``has_hist_actual_inputs`` and ``is_subtotal_or_ratio`` (§4.2)."""
    is_sub_or_ratio = bool(row_meta.get("is_subtotal_or_ratio"))
    has_hist_inputs = bool(row_meta.get("has_hist_actual_inputs"))
    row_type = str(row_meta.get("row_type") or "flow")
    has_ratio_formula = bool(row_meta.get("has_ratio_formula"))

    if has_ratio_formula and row_type == "ratio":
        return "check"

    # Inspect actual-column cell categories for this row
    actual_formula_cnt = 0
    actual_vert_formula_cnt = 0
    actual_input_cnt = 0
    for col_info in actual_cols:
        coord = f"{col_info['col']}{row_num}"
        cmeta = cells.get(coord)
        if not isinstance(cmeta, dict):
            continue
        cat = cmeta.get("category")
        if cat == "formula":
            actual_formula_cnt += 1
            if _is_vertical_subtotal_formula(cmeta.get("formula")):
                actual_vert_formula_cnt += 1
        elif cat == "input":
            actual_input_cnt += 1

    # Pure ratio row: check if computed by formula; if entered directly as actuals with 0 formulas, still check unless non-formula
    if row_type == "ratio":
        if actual_formula_cnt > 0 or not actual_input_cnt:
            return "check"
        return "fill"

    # If the row has historical actual constant inputs and no vertical subtotal formulas in actual cols -> fill
    if (has_hist_inputs or (actual_input_cnt > 0 and actual_formula_cnt == 0)) and actual_vert_formula_cnt == 0:
        return "fill"
    if has_ratio_formula:
        return "check"
    if is_sub_or_ratio:
        return "check"
    if actual_formula_cnt > 0 and actual_input_cnt == 0:
        return "check"
    return "fill"


_MODEL_EPS_RE = re.compile(
    r"(?:\beps\b|\bepads\b|\bper\s+(?:ordinary\s+|diluted\s+|basic\s+)?(?:share|ads)\b|每股收益|每股盈利|每份.*收益)",
    re.IGNORECASE,
)
_MODEL_SHARES_RE = re.compile(
    r"(?:\bshares?\b|\bads\b|股数|股本)(?!.*per\s+(?:share|ads))",
    re.IGNORECASE,
)
_MODEL_COUNT_RE = re.compile(
    r"(?:\borders?\b|\btrips?\b|\brides?\b|\busers?\b|\bcustomers?\b|\bsubscribers?\b|\bmerchants?\b"
    r"|\bstores?\b|\bemployees?\b|\bheadcount\b|\bmau\b|\bdau\b|订单数|单量|用户数|月活|日活|员工数|门店数)",
    re.IGNORECASE,
)


def _classify_model_row_value_kind(row_meta: dict[str, Any]) -> str:
    row_type = str(row_meta.get("row_type") or "")
    label = str(row_meta.get("label") or "")
    num_fmt = str(row_meta.get("num_fmt") or "")
    if row_type == "eps" or _MODEL_EPS_RE.search(label):
        return "per_share"
    if row_type == "ratio" or "%" in num_fmt or "%" in label or "margin" in label.lower() or "rate" in label.lower() or "率" in label:
        return "percent"
    if _MODEL_SHARES_RE.search(label) and not _MODEL_EPS_RE.search(label):
        return "shares"
    if _MODEL_COUNT_RE.search(label) and not any(k in label.lower() for k in ("revenue", "value", "gov", "gmv", "booking", "cost", "expense", "income")):
        return "count"
    return "money"


def _infer_row_percent_storage(
    row_meta: dict[str, Any],
    row_num: int,
    actual_cols: list[dict[str, Any]],
    cells: dict[str, Any],
    default_storage: str,
) -> str:
    num_fmt = str(row_meta.get("num_fmt") or "")
    if "%" in num_fmt:
        return "fraction"
    vals: list[float] = []
    for col_info in actual_cols:
        cmeta = cells.get(f"{col_info['col']}{row_num}")
        if isinstance(cmeta, dict):
            v = _normalize_number(cmeta.get("cached_value"))
            if v is not None and abs(v) > 0:
                vals.append(abs(float(v)))
    if vals:
        if max(vals) <= 1.0:
            return "fraction"
        if min(vals) > 1.5:
            return "points"
    return default_storage


_CALENDAR_YEAR_HDR_RE = re.compile(r"^\s*CY\s*'?\d{2,4}", re.IGNORECASE)


def _extract_sheet_columns(
    sh_data: dict[str, Any],
    fye_month: int,
    *,
    sheet_name: str = "",
    warnings: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Extract sorted period columns with resolved ``(start_date, end_date, span)``.

    For non-December fiscal year-ends (``fye_month != 12``), calendar-year labeled
    columns such as ``CY2025`` are skipped and noted in ``warnings`` rather than
    misaligned against fiscal periods.
    """
    p_axis = sh_data.get("period_axis") or {}
    cols_raw = p_axis.get("columns") or {}
    out: list[dict[str, Any]] = []
    for col_l, cmeta in cols_raw.items():
        if not isinstance(cmeta, dict) or cmeta.get("kind") not in ("annual", "quarter"):
            continue
        raw_hdr = str(cmeta.get("raw") or "").strip()
        if fye_month != 12 and _CALENDAR_YEAR_HDR_RE.match(raw_hdr):
            if warnings is not None:
                sh_prefix = f"工作表 {sheet_name}：" if sheet_name else ""
                warnings.append(
                    f"{sh_prefix}财年截止月为 {fye_month} 月，跳过自然年列 {raw_hdr}（列 {col_l}），不参与比对"
                )
            continue
        rng = _col_period_range(cmeta, fye_month)
        if rng is None:
            continue
        start_d, end_d, span = rng
        out.append(
            {
                "col": str(col_l),
                "col_index": int(cmeta.get("col_index") or 0),
                "raw": str(cmeta.get("raw") or cmeta.get("normalized") or col_l),
                "normalized": str(cmeta.get("normalized") or cmeta.get("raw") or col_l),
                "kind": str(cmeta.get("kind")),
                "is_forecast": bool(cmeta.get("is_forecast", False)),
                "is_fiscal_labeled": bool(cmeta.get("is_fiscal_labeled", False)),
                "start_date": start_d,
                "end_date": end_d,
                "duration_span": span,
            }
        )
    out.sort(key=lambda c: (c["end_date"], 0 if c["kind"] == "quarter" else 1, c["col_index"]))
    return out


def _is_weighted_avg_shares_row(value_kind: str, section: str, label: str) -> bool:
    if value_kind != "shares":
        return False
    low = (label or "").lower()
    if section == "income_statement" and not any(k in low for k in ("ending", "end of", "期末")):
        return True
    return any(k in low for k in ("weighted", "average", "avg", "加权平均"))


_OPENING_BALANCE_LABEL_RE = re.compile(r"(?:\bbeginning\b|期初)", re.IGNORECASE)


def _extract_model_rows(
    sheet: str,
    sh_data: dict[str, Any],
    actual_cols: list[dict[str, Any]],
    default_pct_storage: str,
    warnings: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Extract mappable model rows from a sheet's ``line_item_map`` (fault-isolated per row)."""
    lim = sh_data.get("line_item_map") or {}
    cells = sh_data.get("cells") or {}
    rows: list[dict[str, Any]] = []

    def _row_sort_key(k: str) -> tuple[int, str]:
        try:
            return (int(k), str(k))
        except ValueError:
            return (10**9, str(k))

    for r_str in sorted(lim.keys(), key=_row_sort_key):
        try:
            rmeta = lim[r_str]
            if not isinstance(rmeta, dict):
                continue
            section = str(rmeta.get("section") or "general")
            if section == "consensus":
                continue
            row_type = str(rmeta.get("row_type") or "flow")
            if row_type == "reconciliation":
                continue
            label = str(rmeta.get("label") or "").strip()
            if not label:
                continue
            if row_type == "not_applicable" and _OPENING_BALANCE_LABEL_RE.search(label):
                continue
            row_num = int(rmeta.get("row") if rmeta.get("row") is not None else r_str)
            role = _classify_model_row_role(rmeta, row_num, actual_cols, cells)
            value_kind = _classify_model_row_value_kind(rmeta)
            pct_storage = (
                _infer_row_percent_storage(rmeta, row_num, actual_cols, cells, default_pct_storage)
                if value_kind == "percent"
                else None
            )

            # Weighted-average shares on Income Statement are duration facts even when fingerprint tags them ending_balance
            is_instant_row = row_type == "ending_balance" and not _is_weighted_avg_shares_row(
                value_kind, section, label
            )

            # Collect actual numeric values by column
            actual_values: list[dict[str, Any]] = []
            for col_info in actual_cols:
                coord = f"{col_info['col']}{row_num}"
                cmeta = cells.get(coord)
                if not isinstance(cmeta, dict):
                    continue
                val = _normalize_number(cmeta.get("cached_value"))
                if val is None:
                    continue
                ptype = "instant" if is_instant_row else "duration"
                p_start = None if ptype == "instant" else col_info["start_date"]
                p_span = "instant" if ptype == "instant" else col_info["duration_span"]
                actual_values.append(
                    {
                        "col": col_info["col"],
                        "cell": coord,
                        "period_raw": col_info["raw"],
                        "period_norm": col_info["normalized"],
                        "kind": col_info["kind"],
                        "ptype": ptype,
                        "start_date": p_start,
                        "end_date": col_info["end_date"],
                        "span": p_span,
                        "value": float(val),
                        "category": cmeta.get("category"),
                        "subcategory": cmeta.get("subcategory"),
                        "formula": cmeta.get("formula"),
                    }
                )

            row_key = f"{sheet}|{section}|{label}"
            rows.append(
                {
                    "row_key": row_key,
                    "sheet": sheet,
                    "section": section,
                    "label": label,
                    "row_hint": row_num,
                    "row_type": row_type,
                    "role": role,
                    "value_kind": value_kind,
                    "percent_storage": pct_storage,
                    "num_fmt": rmeta.get("num_fmt"),
                    "actual_values": actual_values,
                    "is_instant": is_instant_row,
                }
            )
        except Exception as exc:
            if warnings is not None:
                warnings.append(f"sheet {sheet} row {r_str}: skipped malformed row entry ({exc})")
    return rows


def _nearest_power_of_ten(ratio: float, rel_tol: float = 0.005) -> int | None:
    if not math.isfinite(ratio) or ratio <= 0:
        return None
    exp = round(math.log10(ratio))
    if not (0 <= exp <= 12):
        return None
    scale = 10**exp
    if abs(ratio - scale) / scale <= rel_tol:
        return int(scale)
    return None


def _compatible_statements_for_section(
    section: str,
    row_type: str,
    label: str,
    *,
    is_instant: bool | None = None,
) -> tuple[set[str], set[str]]:
    """Return ``(preferred_statements, allowed_statements)`` for a model row section."""
    is_nongaap = bool(_NON_GAAP_CUE_RE.search(label or ""))
    eff_instant = (row_type == "ending_balance") if is_instant is None else bool(is_instant)
    if eff_instant:
        if section == "cash_flow":
            return {"cash", "balance"}, {"cash", "balance", "other"}
        return {"balance"}, {"balance", "other"}
    if section == "income_statement":
        if is_nongaap:
            return {"non_gaap", "operating", "income"}, {"non_gaap", "operating", "income", "other"}
        return {"income"}, {"income", "operating", "non_gaap", "other"}
    if section == "balance_sheet":
        return {"balance"}, {"balance", "other"}
    if section == "cash_flow":
        low_lbl = (label or "").lower()
        if is_nongaap or "free cash flow" in low_lbl or re.search(r"\bfcf\b", low_lbl) or "自由现金流" in low_lbl:
            return {"cash", "non_gaap"}, {"cash", "non_gaap", "operating", "other"}
        return {"cash"}, {"cash", "operating", "other"}
    if section == "segment_reporting":
        return {"segment", "non_gaap", "income", "operating"}, {"segment", "non_gaap", "income", "operating", "other"}
    if section == "operating_kpi":
        return {"operating", "segment", "non_gaap", "other"}, {"operating", "segment", "non_gaap", "other", "income"}
    return {"income", "balance", "cash", "operating"}, {"income", "balance", "cash", "segment", "operating", "non_gaap", "other"}


def _has_inline_row_unit(label: str) -> bool:
    """Return True if a model row label explicitly declares its own monetary unit/scale (e.g. ``(USD millions)``)."""
    txt = str(label or "").strip()
    if not txt:
        return False
    scale_t, _, _ = _parse_unit_scale_from_text(txt)
    if scale_t is not None:
        return True
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import model_basis  # lazy local import

    scale_mb, _ = model_basis.parse_unit_scale(None, txt)
    return scale_mb is not None


def _infer_sheet_unit_basis(
    *,
    sheet: str,
    model_rows: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    """Infer sheet monetary ``(currency, unit_scale)`` from historical actuals vs snapshot facts (§3.4).

    Requires >=2 distinct model line items (excluding rows that declare their own inline unit)
    and >=2 distinct period end dates landing on the same integer power of 10 (within 0.5% tolerance)
    and a unique ``(currency, unit_scale)`` result.
    """
    money_rows = [
        r
        for r in model_rows
        if r["value_kind"] == "money" and r["actual_values"] and not _has_inline_row_unit(r["label"])
    ]
    money_cands = [c for c in candidates if c["value_kind"] == "money" and c["currency"] and c["dimension"] is None]

    # Map (currency, scale) -> {"rows": set, "periods": set, "evidence": list}
    votes: dict[tuple[str, int], dict[str, Any]] = {}
    non_pow10_notes: list[str] = []

    for mrow in money_rows:
        _, allowed_stmts = _compatible_statements_for_section(
            mrow["section"], mrow["row_type"], mrow["label"], is_instant=mrow.get("is_instant")
        )
        recent_avals = mrow["actual_values"][-4:]
        for cand in money_cands:
            if not (cand["statements"] & allowed_stmts):
                continue
            lscore = _label_similarity(
                mrow["label"],
                cand["labels"],
                sorted(cand["xbrl_concepts"])[0] if cand["xbrl_concepts"] else None,
            )
            if lscore < 0.75:
                continue
            ccy = str(cand["currency"])
            for av in recent_avals:
                mval = av["value"]
                if abs(mval) < 1e-6:
                    continue
                for obs in cand["facts_by_period"].values():
                    if not _period_matches(av["ptype"], av["start_date"], av["end_date"], av["span"], obs["period"]):
                        continue
                    dval = obs["base_value"]
                    if abs(dval) < 1e-6:
                        continue
                    ratio = abs(dval) / abs(mval)
                    scale = _nearest_power_of_ten(ratio, rel_tol=0.005)
                    if scale is not None:
                        vkey = (ccy, scale)
                        bucket = votes.setdefault(vkey, {"rows": set(), "periods": set(), "evidence": []})
                        bucket["rows"].add(mrow["row_key"])
                        pkey_ev = av["end_date"].isoformat()
                        bucket["periods"].add(pkey_ev)
                        ev_item = {
                            "cell": av["cell"],
                            "label": mrow["label"],
                            "period": av["period_raw"],
                            "model_value": mval,
                            "disclosed_value": dval,
                            "disclosed_unit": ccy,
                            "source_id": obs["source_id"],
                        }
                        if not any(
                            e["cell"] == ev_item["cell"] and e["source_id"] == ev_item["source_id"]
                            for e in bucket["evidence"]
                        ):
                            bucket["evidence"].append(ev_item)
                    else:
                        if len(non_pow10_notes) < 5:
                            non_pow10_notes.append(
                                f"{mrow['label']} {av['period_raw']}: 模型={mval:g} vs 披露={dval:g} {ccy}（比值={ratio:.4g}，非 10 的整数次幂）"
                            )

    qualifying = [
        (vkey, b)
        for vkey, b in votes.items()
        if len(b["rows"]) >= 2 and len(b["periods"]) >= 2
    ]

    if len(qualifying) == 1:
        (ccy, scale), bucket = qualifying[0]
        return {
            "unique": True,
            "status": "confirmed",
            "confirmed_by": "value_match",
            "currency": ccy,
            "unit_scale": scale,
            "evidence": bucket["evidence"][:6],
            "reason": f"历史数值比对唯一匹配 {ccy} / {scale}（{len(bucket['rows'])} 个科目、{len(bucket['periods'])} 个期间）",
        }

    if len(qualifying) > 1:
        desc = "；".join(
            f"{ccy} / {sc}（{len(b['rows'])} 科目、{len(b['periods'])} 期）"
            for (ccy, sc), b in sorted(qualifying, key=lambda x: (-len(x[1]["rows"]), x[0]))
        )
        return {
            "unique": False,
            "status": "proposed",
            "confirmed_by": None,
            "currency": None,
            "unit_scale": None,
            "evidence": [],
            "reason": f"推断不唯一，存在多个候选量纲：{desc}；未写入 model_basis，请人工用 model_basis.py declare 确认",
        }

    # Not enough evidence or non-power-of-10 ratios (e.g. FX currency mismatch)
    if votes:
        best_vkey, best_b = max(votes.items(), key=lambda kv: (len(kv[1]["rows"]), len(kv[1]["periods"])))
        reason = (
            f"证据不足（最高候选 {best_vkey[0]} / {best_vkey[1]} 仅匹配 "
            f"{len(best_b['rows'])} 个科目、{len(best_b['periods'])} 个期间，要求至少 2 个科目且合计至少 2 期）；"
            "未写入 model_basis，请用 model_basis.py declare 确认"
        )
        ev_out = best_b["evidence"][:4]
    elif non_pow10_notes:
        reason = (
            "历史数值与披露值比值不是 10 的整数次幂（常见原因：模型币种与披露币种不同）："
            + "；".join(non_pow10_notes[:3])
            + "；未写入 model_basis，请用 model_basis.py declare 确认"
        )
        ev_out = []
    else:
        reason = f"工作表 {sheet} 缺少可与披露快照对齐的历史金额样本，无法推断单位；未写入 model_basis"
        ev_out = []

    return {
        "unique": False,
        "status": "proposed",
        "confirmed_by": None,
        "currency": None,
        "unit_scale": None,
        "evidence": ev_out,
        "reason": reason,
    }


def _value_match_tolerance(disc_base: float, row_scale: float, value_kind: str, raw_value: float | None = None) -> float:
    if value_kind == "per_share":
        return max(abs(disc_base) * 0.005, 0.01)
    if value_kind == "percent":
        # Integer-rounded table percentages (e.g. 11% vs 10.7%) can differ by up to 0.5pp
        if raw_value is not None and float(raw_value).is_integer():
            return max(abs(disc_base) * 0.005, 0.005)
        return max(abs(disc_base) * 0.005, 0.001)
    return max(abs(disc_base) * 0.005, float(row_scale) * 1.0)


def _min_evidence_magnitude(row_scale: float, value_kind: str) -> float:
    """Minimum absolute magnitude (in base units) required for a period match to count as real evidence.

    Prevents near-zero values from falsely confirming via the fixed rounding-unit tolerance.
    """
    if value_kind == "per_share":
        return 0.05
    if value_kind == "percent":
        return 0.005
    return 5.0 * float(row_scale)


def _match_model_row(
    *,
    mrow: dict[str, Any],
    candidates: list[dict[str, Any]],
    sheet_currency: str | None,
    sheet_scale: int | float | None,
) -> dict[str, Any]:
    """Match a single model row against ``candidates`` using tightened §4.3 rules."""
    vkind = mrow["value_kind"]
    pref_stmts, allowed_stmts = _compatible_statements_for_section(
        mrow["section"], mrow["row_type"], mrow["label"], is_instant=mrow.get("is_instant")
    )
    row_is_nongaap = bool(_NON_GAAP_CUE_RE.search(mrow["label"]))
    allow_dim = mrow["section"] in ("segment_reporting", "operating_kpi", "general")

    # Determine candidate row scales to evaluate
    explicit_row_scale: int | float | None = None
    if vkind == "per_share":
        explicit_row_scale = 1
    elif vkind == "percent":
        explicit_row_scale = 1.0 if mrow["percent_storage"] != "points" else 0.01
    elif vkind == "money":
        lbl_scale, _, _ = _parse_unit_scale_from_text(mrow["label"])
        if lbl_scale is None:
            scripts_dir = Path(__file__).resolve().parent
            if str(scripts_dir) not in sys.path:
                sys.path.insert(0, str(scripts_dir))
            import model_basis  # lazy local import

            mb_s, _ = model_basis.parse_unit_scale(None, mrow["label"])
            lbl_scale = mb_s
        explicit_row_scale = lbl_scale if lbl_scale is not None else sheet_scale
    elif vkind == "shares":
        explicit_row_scale = _parse_row_share_scale(mrow["label"])
    elif vkind == "count":
        lbl_scale, _, _ = _parse_unit_scale_from_text(mrow["label"])
        explicit_row_scale = lbl_scale

    if explicit_row_scale is not None:
        scales_to_try: list[float] = [float(explicit_row_scale)]
    elif vkind in ("shares", "count"):
        base_s = [float(sheet_scale)] if sheet_scale else []
        scales_to_try = base_s + [s for s in (1e6, 1e3, 1.0, 1e4, 1e8, 1e9) if s not in base_s]
    else:
        scales_to_try = []

    is_multi_scale_trial = len(scales_to_try) > 1

    # Collect up to 4 most recent distinct end-date actual periods overlapping snapshots
    all_avals = mrow["actual_values"]
    compat_cands: list[dict[str, Any]] = []
    for cand in candidates:
        if cand["value_kind"] != vkind:
            # Cross-kind match allowed only in operating_kpi and always capped at proposed below
            if not (mrow["section"] == "operating_kpi" and {cand["value_kind"], vkind} <= {"count", "money"}):
                continue
        if vkind in ("money", "per_share") and sheet_currency and cand["currency"] and cand["currency"] != sheet_currency:
            continue
        if not (cand["statements"] & allowed_stmts):
            continue
        if cand["dimension"] is not None and not allow_dim:
            continue
        if not row_is_nongaap and cand["is_nongaap"] and not (cand["statements"] & pref_stmts):
            continue
        compat_cands.append(cand)

    if all_avals and compat_cands:
        all_obs_periods: list[dict[str, Any]] = []
        seen_p: set[tuple[Any, ...]] = set()
        for c in compat_cands:
            for pk, obs in c["facts_by_period"].items():
                if pk not in seen_p:
                    seen_p.add(pk)
                    all_obs_periods.append(obs["period"])
        comparable_avals = [
            av
            for av in all_avals
            if any(_period_matches(av["ptype"], av["start_date"], av["end_date"], av["span"], fp) for fp in all_obs_periods)
        ]
        pool_avals = comparable_avals if comparable_avals else all_avals
        distinct_ends = sorted({av["end_date"] for av in pool_avals})[-4:]
        allowed_ends = set(distinct_ends)
        target_avals = [av for av in pool_avals if av["end_date"] in allowed_ends]
    else:
        target_avals = all_avals[-4:]

    scored: list[dict[str, Any]] = []

    for cand in compat_cands:
        concept_first = sorted(cand["xbrl_concepts"])[0] if cand["xbrl_concepts"] else None
        lscore = _label_similarity(mrow["label"], cand["labels"], concept_first)
        in_pref_stmt = bool(cand["statements"] & pref_stmts)
        is_cross_kind = cand["value_kind"] != vkind

        best_eval: dict[str, Any] | None = None
        if target_avals and scales_to_try:
            for sc in scales_to_try:
                matched_periods: list[str] = []
                matched_end_dates: set[str] = set()
                mismatched_periods = 0
                signs: set[int] = set()
                max_rel_diff = 0.0
                min_mag = _min_evidence_magnitude(sc, vkind)
                for av in target_avals:
                    matched_obs: dict[str, Any] | None = None
                    for obs in cand["facts_by_period"].values():
                        if _period_matches(av["ptype"], av["start_date"], av["end_date"], av["span"], obs["period"]):
                            matched_obs = obs
                            break
                    if matched_obs is None:
                        continue
                    m_base = av["value"] * sc
                    d_base = matched_obs["base_value"]
                    tol = _value_match_tolerance(d_base, sc, vkind, matched_obs["raw_value"])
                    diff = abs(abs(m_base) - abs(d_base))
                    if diff <= tol:
                        # If EITHER side is below the near-zero magnitude floor, do not count as matching evidence
                        if abs(m_base) < min_mag or abs(d_base) < min_mag:
                            continue
                        rel_d = diff / max(abs(d_base), 1e-9) if abs(d_base) > 1e-9 else 0.0
                        matched_periods.append(av["period_raw"])
                        matched_end_dates.add(av["end_date"].isoformat())
                        max_rel_diff = max(max_rel_diff, rel_d)
                        signs.add(1 if (m_base * d_base) >= 0 else -1)
                    else:
                        mismatched_periods += 1

                if not matched_end_dates:
                    continue
                if len(signs) > 1:
                    # Inconsistent sign flip across informative periods -> not a clean match
                    continue
                sign_val: int | None = next(iter(signs)) if len(signs) == 1 else None
                eval_obj = {
                    "scale": sc,
                    "sign": sign_val,
                    "matched_periods": matched_periods,
                    "matched_end_dates": sorted(matched_end_dates),
                    "mismatched_periods": mismatched_periods,
                    "max_rel_diff": max_rel_diff,
                }
                if best_eval is None or (
                    len(eval_obj["matched_end_dates"]) > len(best_eval["matched_end_dates"])
                    or (
                        len(eval_obj["matched_end_dates"]) == len(best_eval["matched_end_dates"])
                        and eval_obj["mismatched_periods"] < best_eval["mismatched_periods"]
                    )
                    or (
                        len(eval_obj["matched_end_dates"]) == len(best_eval["matched_end_dates"])
                        and eval_obj["mismatched_periods"] == best_eval["mismatched_periods"]
                        and eval_obj["max_rel_diff"] < best_eval["max_rel_diff"]
                    )
                ):
                    best_eval = eval_obj

        if best_eval is not None or lscore >= 0.75:
            scored.append(
                {
                    "cand": cand,
                    "label_score": lscore,
                    "in_pref_stmt": in_pref_stmt,
                    "is_cross_kind": is_cross_kind,
                    "is_multi_scale_trial": is_multi_scale_trial,
                    "matched_periods": best_eval["matched_periods"] if best_eval else [],
                    "matched_end_dates": best_eval["matched_end_dates"] if best_eval else [],
                    "mismatched_periods": best_eval["mismatched_periods"] if best_eval else 0,
                    "max_rel_diff": best_eval["max_rel_diff"] if best_eval else None,
                    "sign": best_eval["sign"] if best_eval else None,
                    "scale": best_eval["scale"] if best_eval else explicit_row_scale,
                }
            )

    def _row_scale_field(sc_val: float | int | None) -> int | float | None:
        if vkind == "percent":
            return None
        if sc_val is None:
            return None
        clean_sc = int(sc_val) if float(sc_val).is_integer() else float(sc_val)
        if vkind == "money" and sheet_scale is not None and abs(float(clean_sc) - float(sheet_scale)) <= 1e-6:
            return None
        return clean_sc

    def _cand_summary(item: dict[str, Any]) -> dict[str, Any]:
        c = item["cand"]
        out_c: dict[str, Any] = {
            "label": c["primary_label"],
            "statement": c["statement"],
            "sources": c["sources"],
            "label_score": item["label_score"],
            "matched_periods": item["matched_periods"],
            "sign": item["sign"],
        }
        if item["max_rel_diff"] is not None:
            out_c["max_rel_diff"] = round(float(item["max_rel_diff"]), 6)
        if c["dimension"] is not None:
            out_c["dimension"] = c["dimension"]
        return out_c

    last_period = all_avals[-1]["period_norm"] if all_avals else None
    base_record: dict[str, Any] = {
        "row_key": mrow["row_key"],
        "sheet": mrow["sheet"],
        "section": mrow["section"],
        "label": mrow["label"],
        "row_hint": mrow["row_hint"],
        "row_type": mrow["row_type"],
        "role": mrow["role"],
        "value_kind": vkind,
        "scale": _row_scale_field(explicit_row_scale),
        "sign": None,
        "percent_storage": mrow["percent_storage"],
        "sources": [],
        "status": "unmapped",
        "confirmed_by": None,
        "match_evidence": None,
        "last_filled_period": last_period,
        "note": "",
    }

    if not scored:
        return base_record

    # Tier 1: Strong value matches (>=2 distinct period end dates, 0 mismatched comparable periods)
    strong = [s for s in scored if len(s["matched_end_dates"]) >= 2 and s["mismatched_periods"] == 0]
    if strong:
        # Strict rule: if >1 distinct candidates match on >=2 distinct period end dates, NEVER break ties by label score -> ambiguous.
        if len(strong) > 1:
            strong.sort(
                key=lambda s: (
                    -len(s["matched_end_dates"]),
                    -s["label_score"],
                    float(s["max_rel_diff"] or 0.0),
                    s["cand"]["primary_label"],
                )
            )
            base_record["status"] = "ambiguous"
            base_record["candidates"] = [_cand_summary(s) for s in strong[:6]]
            return base_record

        win = strong[0]
        # Confirmation requires label agreement in addition to unique multi-period numeric match:
        # either same canonical synonym key, or (no synonym conflict AND lexical label_score >= 0.5).
        m_canon_row = _canonical_synonym_key(mrow["label"], strip_gaap_prefix=not row_is_nongaap)
        cand_canons_strict: set[str] = set()
        for lb in win["cand"]["labels"]:
            lb_ng = bool(_NON_GAAP_CUE_RE.search(lb or ""))
            ck = _canonical_synonym_key(lb, strip_gaap_prefix=not lb_ng)
            if ck:
                cand_canons_strict.add(ck)
        for xc in win["cand"]["xbrl_concepts"]:
            ck = _canonical_synonym_key(_camel_to_words(xc), strip_gaap_prefix=True)
            if ck:
                cand_canons_strict.add(ck)
        same_synonym_key = bool(m_canon_row and m_canon_row in cand_canons_strict)
        has_synonym_conflict = bool(m_canon_row and cand_canons_strict and m_canon_row not in cand_canons_strict)
        has_weak_label = (not same_synonym_key) and (win["label_score"] < 0.5)

        # Downgrade to `proposed` if sign is undetermined, cross-kind matched, multi-scale trial, or label does not agree
        if (
            win["sign"] is None
            or win["is_cross_kind"]
            or win["is_multi_scale_trial"]
            or has_synonym_conflict
            or has_weak_label
        ):
            base_record["status"] = "proposed"
            base_record["scale"] = _row_scale_field(win["scale"])
            base_record["sign"] = win["sign"]
            base_record["candidates"] = [_cand_summary(win)]
            reasons: list[str] = []
            if win["sign"] is None:
                reasons.append("符号无法确定")
            if win["is_cross_kind"]:
                reasons.append("跨类型匹配（count/shares 与 money）")
            if win["is_multi_scale_trial"]:
                reasons.append("由多种单位倍数试配得到")
            if has_synonym_conflict:
                reasons.append("标签属于不同的已知同义词组")
            elif has_weak_label:
                reasons.append(f"标签相似度不足（{win['label_score']:.2f} < 0.50）")
            base_record["note"] = "；".join(reasons) + "，降级为 proposed"
            return base_record

        base_record["sources"] = win["cand"]["sources"]
        base_record["scale"] = _row_scale_field(win["scale"])
        base_record["sign"] = win["sign"]
        base_record["status"] = "confirmed"
        base_record["confirmed_by"] = "value_match"
        base_record["match_evidence"] = {
            "periods": win["matched_periods"],
            "max_rel_diff": round(float(win["max_rel_diff"] or 0.0), 6),
        }
        return base_record

    # Tier 2: 1 distinct period end date value match + label match, OR label-only match -> proposed;
    # multiple candidates matching on values -> ambiguous (no label tiebreak)
    one_p_val = [s for s in scored if len(s["matched_end_dates"]) >= 1 and s["mismatched_periods"] == 0]
    if len(one_p_val) > 1:
        one_p_val.sort(
            key=lambda s: (
                -len(s["matched_end_dates"]),
                -s["label_score"],
                float(s["max_rel_diff"] or 0.0),
                s["cand"]["primary_label"],
            )
        )
        base_record["status"] = "ambiguous"
        base_record["candidates"] = [_cand_summary(s) for s in one_p_val[:6]]
        return base_record

    if len(one_p_val) == 1:
        item = one_p_val[0]
        base_record["status"] = "proposed"
        base_record["scale"] = _row_scale_field(item["scale"])
        base_record["sign"] = item["sign"]
        base_record["candidates"] = [_cand_summary(item)]
        return base_record

    # Label-only candidates (e.g., new model with no history)
    lbl_only = [s for s in scored if s["label_score"] >= 0.75]
    if lbl_only:
        lbl_only.sort(
            key=lambda s: (
                0 if s["in_pref_stmt"] else 1,
                0 if s["cand"]["dimension"] is None else 1,
                -s["label_score"],
                -len(s["matched_end_dates"]),
                s["cand"]["primary_label"],
            )
        )
        base_record["status"] = "proposed"
        base_record["candidates"] = [_cand_summary(s) for s in lbl_only[:5]]
        return base_record

    return base_record


def _source_ref_matches_fact(
    src_ref: dict[str, Any],
    fact: dict[str, Any],
    src_meta: dict[str, Any],
    sheet_currency: str | None,
    *,
    fact_table_index: int | None = None,
    require_known_currency: bool = False,
) -> bool:
    """Return True iff ``fact`` (from ``src_meta``) satisfies a mapping ``sources`` entry."""
    kind = str(src_ref.get("kind") or "")
    needs_ccy = fact.get("value_kind") in ("money", "per_share")
    fact_ccy = str(fact.get("currency") or "").strip().upper() or None
    sheet_ccy = str(sheet_currency or "").strip().upper() or None
    if kind == "xbrl":
        if str(src_meta.get("kind") or "") != "xbrl" and not fact.get("concept"):
            return False
        if str(fact.get("concept") or "") != str(src_ref.get("concept") or ""):
            return False
        ref_dim = src_ref.get("dimension") or None
        fact_dim = fact.get("dimension") or None
        if ref_dim != fact_dim:
            return False
        if needs_ccy:
            if require_known_currency:
                if not sheet_ccy or not fact_ccy or fact_ccy != sheet_ccy:
                    return False
            elif sheet_ccy and fact_ccy and fact_ccy != sheet_ccy:
                return False
        return True
    if kind == "table":
        if str(src_meta.get("kind") or "") != "table":
            return False
        ref_sf = src_ref.get("source_file")
        if ref_sf:
            src_path_raw = str(src_meta.get("path") or "").strip()
            fact_sf = Path(src_path_raw).name if src_path_raw else str(fact.get("source_id") or "")
            if fact_sf and fact_sf != str(ref_sf):
                return False
        ref_tbl = src_ref.get("table")
        if ref_tbl is not None and str(ref_tbl).strip():
            fact_tbl = str((fact.get("locator") or {}).get("table") or "").strip()
            if fact_tbl != str(ref_tbl).strip():
                return False
        ref_tidx = src_ref.get("table_index")
        if ref_tidx is not None or fact_table_index is not None:
            if ref_tidx is None or fact_table_index is None or int(fact_table_index) != int(ref_tidx):
                return False
        ref_dt = src_ref.get("document_type")
        if ref_dt and src_meta.get("document_type") and str(src_meta.get("document_type")) != str(ref_dt):
            return False
        ref_stmt = src_ref.get("statement")
        if ref_stmt and str(fact.get("statement") or "") != str(ref_stmt):
            return False
        ref_dim = src_ref.get("dimension") or None
        fact_dim = fact.get("dimension") or None
        if ref_dim != fact_dim:
            return False
        if _normalize_label_for_match(str(fact.get("label") or "")) != _normalize_label_for_match(
            str(src_ref.get("label") or "")
        ):
            return False
        if needs_ccy:
            if require_known_currency:
                if not sheet_ccy or not fact_ccy or fact_ccy != sheet_ccy:
                    return False
            elif sheet_ccy and fact_ccy and fact_ccy != sheet_ccy:
                return False
        return True
    return False


def _collect_facts_for_sources(
    sources: list[dict[str, Any]],
    loaded_snapshots: list[dict[str, Any]],
    sheet_currency: str | None,
) -> tuple[list[dict[str, Any]], bool]:
    """Return ``(matching_facts_with_snap_idx, found_in_latest_snapshot)`` for a row's ``sources`` list."""
    if not sources or not loaded_snapshots:
        return [], False
    latest_idx = len(loaded_snapshots) - 1
    matched: list[dict[str, Any]] = []
    found_in_latest = False

    for snap_idx, snap_wrap in enumerate(loaded_snapshots):
        sdata = snap_wrap["data"]
        sources_by_id = {
            str(s.get("source_id")): s
            for s in (sdata.get("sources") or [])
            if isinstance(s, dict) and s.get("source_id")
        }
        snap_facts = sdata.get("facts") or []
        fact_table_indices = _assign_snapshot_table_indices(snap_facts, sources_by_id)
        for fact_pos, fact in enumerate(snap_facts):
            if not isinstance(fact, dict):
                continue
            src_meta = sources_by_id.get(str(fact.get("source_id") or ""), {})
            for s_order, sref in enumerate(sources):
                if isinstance(sref, dict) and _source_ref_matches_fact(
                    sref,
                    fact,
                    src_meta,
                    sheet_currency,
                    fact_table_index=fact_table_indices[fact_pos],
                ):
                    matched.append({"fact": fact, "snap_idx": snap_idx, "source_order": s_order})
                    if snap_idx == latest_idx:
                        found_in_latest = True
                    break
    return matched, found_in_latest


def _check_comparable_period_discrepancies(
    *,
    row_rec: dict[str, Any],
    mrow: dict[str, Any],
    matched_facts: list[dict[str, Any]],
    sheet_scale: int | float | None,
) -> list[dict[str, Any]]:
    """Detect comparable-period value mismatches or ``restated: true`` flags (§4.5 Check 3)."""
    vkind = str(row_rec.get("value_kind") or mrow["value_kind"])
    if vkind == "per_share":
        eff_scale = 1.0
    elif vkind == "percent":
        pct_st = row_rec.get("percent_storage") or mrow.get("percent_storage") or "fraction"
        eff_scale = 1.0 if pct_st != "points" else 0.01
    elif row_rec.get("scale") is not None:
        eff_scale = float(row_rec["scale"])
    elif sheet_scale is not None:
        eff_scale = float(sheet_scale)
    else:
        return []

    # Index best disclosed fact per period (prefer latest snapshot, then earliest source_order, then non-derived)
    best_by_period: dict[tuple[Any, ...], dict[str, Any]] = {}
    for item in matched_facts:
        fact = item["fact"]
        fp = fact.get("period")
        if not isinstance(fp, dict):
            continue
        pk = _series_period_key(fp)
        prev = best_by_period.get(pk)
        if prev is None:
            best_by_period[pk] = item
        else:
            cur_key = (item["snap_idx"], -item["source_order"], 0 if fact.get("derived") else 1)
            prev_key = (prev["snap_idx"], -prev["source_order"], 0 if prev["fact"].get("derived") else 1)
            if cur_key > prev_key:
                best_by_period[pk] = item

    discrepancies: list[dict[str, Any]] = []
    for av in mrow["actual_values"]:
        best_item: dict[str, Any] | None = None
        for item in best_by_period.values():
            if _period_matches(av["ptype"], av["start_date"], av["end_date"], av["span"], item["fact"]["period"]):
                best_item = item
                break
        if best_item is None:
            continue
        fact = best_item["fact"]
        f_val = _normalize_number(fact.get("value"))
        f_sc = _normalize_number(fact.get("unit_scale"))
        if f_val is None or f_sc is None or f_sc <= 0:
            continue
        d_base = float(f_val) * float(f_sc)
        m_base = float(av["value"]) * eff_scale
        tol = _value_match_tolerance(d_base, eff_scale, vkind, float(f_val))
        row_sign = row_rec.get("sign")
        if row_sign in (1, -1):
            expected_m_base = d_base * float(row_sign)
            signed_diff = abs(m_base - expected_m_base)
            abs_diff = abs(abs(m_base) - abs(d_base))
            diff = signed_diff
            sign_flipped = (signed_diff > tol) and (abs_diff <= tol)
        else:
            diff = abs(abs(m_base) - abs(d_base))
            sign_flipped = False
        is_restated = bool(fact.get("restated", False))
        if diff > tol or is_restated:
            disc_in_model_units = (d_base / eff_scale) if eff_scale > 0 else d_base
            rel_diff = diff / max(abs(d_base), 1e-9) if abs(d_base) > 1e-9 else 0.0
            if sign_flipped:
                reason_str = "可比期符号翻转（披露值与模型符号不一致）"
            elif is_restated and diff <= tol:
                reason_str = "XBRL 标记为重述（restated=true）"
            else:
                reason_str = "可比期披露值与模型不一致"
            discrepancies.append(
                {
                    "row_key": row_rec["row_key"],
                    "sheet": row_rec["sheet"],
                    "label": row_rec["label"],
                    "period": av["period_raw"],
                    "period_end": av["end_date"].isoformat(),
                    "model_value": av["value"],
                    "disclosed_value": round(disc_in_model_units, 6),
                    "disclosed_raw_value": float(f_val),
                    "disclosed_unit_scale": float(f_sc),
                    "rel_diff": round(rel_diff, 6),
                    "restated": is_restated,
                    "sign_flipped": sign_flipped,
                    "source_id": str(fact.get("source_id") or ""),
                    "reason": reason_str,
                }
            )
    return discrepancies


def _collect_unmatched_disclosed_items(
    *,
    candidates: list[dict[str, Any]],
    mapped_rows: list[dict[str, Any]],
    sheet_currencies: set[str],
) -> list[dict[str, Any]]:
    """Return disclosed items present in the latest snapshot that have no mapped model row (§4.5)."""
    covered_xbrl: set[tuple[str, str | None]] = set()
    covered_table: set[tuple[str | None, str, str | None]] = set()
    for r in mapped_rows:
        if r.get("status") not in ("confirmed", "proposed", "skip"):
            continue
        srcs = list(r.get("sources") or [])
        if not srcs and r.get("status") == "proposed":
            for c in (r.get("candidates") or [])[:1]:
                srcs.extend(c.get("sources") or [])
        for s in srcs:
            if not isinstance(s, dict):
                continue
            if s.get("kind") == "xbrl" and s.get("concept"):
                covered_xbrl.add((str(s["concept"]), s.get("dimension") or None))
            elif s.get("kind") == "table" and s.get("label"):
                covered_table.add(
                    (
                        s.get("statement"),
                        _normalize_label_for_match(str(s["label"])),
                        s.get("dimension") or None,
                    )
                )

    unmatched: list[dict[str, Any]] = []
    seen_keys: set[tuple[Any, ...]] = set()
    for cand in candidates:
        if not cand.get("in_latest_snapshot"):
            continue
        if sheet_currencies and cand["value_kind"] in ("money", "per_share") and cand["currency"]:
            if cand["currency"] not in sheet_currencies:
                continue
        is_cov = False
        for s in cand.get("all_sources") or cand.get("sources") or []:
            if s.get("kind") == "xbrl" and (str(s.get("concept") or ""), s.get("dimension") or None) in covered_xbrl:
                is_cov = True
                break
            if s.get("kind") == "table" and (
                s.get("statement"),
                _normalize_label_for_match(str(s.get("label") or "")),
                s.get("dimension") or None,
            ) in covered_table:
                is_cov = True
                break
        if is_cov:
            continue
        ukey = (cand["statement"], _normalize_label_for_match(cand["primary_label"]), cand["dimension_norm"], cand["value_kind"])
        if ukey in seen_keys:
            continue
        seen_keys.add(ukey)
        # Pick latest period observation for summary display
        latest_obs = max(
            cand["facts_by_period"].values(),
            key=lambda o: (str(o["period"].get("end") or ""), str(o["period"].get("span") or "")),
        )
        unmatched.append(
            {
                "statement": cand["statement"],
                "label": cand["primary_label"],
                "dimension": cand["dimension"],
                "value_kind": cand["value_kind"],
                "currency": cand["currency"],
                "latest_period": f"{latest_obs['period'].get('span')}:{latest_obs['period'].get('end')}",
                "latest_value": latest_obs["raw_value"],
                "unit_scale": latest_obs["unit_scale"],
                "concept": sorted(cand["xbrl_concepts"])[0] if cand["xbrl_concepts"] else None,
            }
        )

    unmatched.sort(key=lambda u: (_STMT_PRIORITY.get(u["statement"], 9), u["statement"], u["dimension"] or "", u["label"]))
    return unmatched


def _render_mapping_report(
    *,
    ticker: str,
    mapping_doc: dict[str, Any],
    snapshot_rels: list[str],
    sheet_basis_notes: dict[str, str],
    row_change_items: list[dict[str, Any]],
    stale_items: list[dict[str, Any]],
    basis_changes: list[dict[str, Any]],
    unmatched_disclosed: list[dict[str, Any]],
    warnings: list[str],
) -> str:
    """Render concise Markdown mapping report (§4.3, §4.5, §3.4)."""
    rows = mapping_doc.get("rows") or []
    counts: dict[str, int] = {"confirmed": 0, "proposed": 0, "ambiguous": 0, "unmapped": 0, "stale": 0, "skip": 0}
    fill_counts: dict[str, int] = dict(counts)
    check_counts: dict[str, int] = dict(counts)
    for r in rows:
        st = str(r.get("status") or "unmapped")
        counts[st] = counts.get(st, 0) + 1
        if r.get("role") == "check":
            check_counts[st] = check_counts.get(st, 0) + 1
        else:
            fill_counts[st] = fill_counts.get(st, 0) + 1

    lines: list[str] = [
        f"# Actuals Line-Item Mapping Report ({ticker})",
        "",
        "## 摘要",
        f"- 快照：{', '.join(snapshot_rels) if snapshot_rels else '(无)'}",
        f"- 总行数：{len(rows)}（confirmed={counts['confirmed']}, proposed={counts['proposed']}, "
        f"ambiguous={counts['ambiguous']}, unmapped={counts['unmapped']}, stale={counts['stale']}, skip={counts['skip']}）",
        f"- `fill` 行：confirmed={fill_counts['confirmed']}, proposed={fill_counts['proposed']}, "
        f"ambiguous={fill_counts['ambiguous']}, unmapped={fill_counts['unmapped']}, stale={fill_counts['stale']}, skip={fill_counts['skip']}",
        f"- `check` 行：confirmed={check_counts['confirmed']}, proposed={check_counts['proposed']}, "
        f"ambiguous={check_counts['ambiguous']}, unmapped={check_counts['unmapped']}, stale={check_counts['stale']}, skip={check_counts['skip']}",
        "",
        "## 单位声明与推断（model_basis）",
    ]
    mb = mapping_doc.get("model_basis") or {}
    lines.append(
        f"- 财年截止月：{mb.get('fiscal_year_end_month') or '-'}；百分比存法：{mb.get('percent_storage') or 'fraction'}"
    )
    for sname, sinfo in (mb.get("sheets") or {}).items():
        note_s = sheet_basis_notes.get(sname) or ""
        lines.append(
            f"- **{sname}**：currency={sinfo.get('currency') or '-'}, unit_scale={sinfo.get('unit_scale') or '-'}, "
            f"status={sinfo.get('status') or '-'}, confirmed_by={sinfo.get('confirmed_by') or '-'}"
            + (f" — {note_s}" if note_s else "")
        )
    lines.append("")

    # Confirmed rows
    conf_rows = [r for r in rows if r.get("status") == "confirmed"]
    lines.append(f"## 已确认映射（{len(conf_rows)}）")
    if conf_rows:
        lines.append("| 工作表 | 分节 | 模型行 | 角色 | 量纲/符号 | 确认方式 | 首选来源 | 匹配期间 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
        for r in conf_rows:
            s0 = (r.get("sources") or [{}])[0]
            src_desc = (
                f"xbrl:{s0.get('concept')}"
                if s0.get("kind") == "xbrl"
                else f"table:{s0.get('statement')}/{s0.get('label')}"
                if s0.get("kind") == "table"
                else "-"
            )
            ev = r.get("match_evidence") or {}
            per_s = ", ".join(ev.get("periods") or []) or "-"
            sc_s = str(r.get("scale")) if r.get("scale") is not None else "sheet"
            lines.append(
                f"| {r['sheet']} | {r['section']} | {r['label']} | {r['role']} | "
                f"{r['value_kind']}/{sc_s}/sign={r['sign']} | {r.get('confirmed_by') or '-'} | {src_desc} | {per_s} |"
            )
    else:
        lines.append("（无）")
    lines.append("")

    # Pending rows (proposed / ambiguous / unmapped / stale)
    pend_rows = [r for r in rows if r.get("status") in ("proposed", "ambiguous", "unmapped", "stale")]
    lines.append(f"## 待定映射（{len(pend_rows)}）")
    if pend_rows:
        for r in pend_rows:
            cands = r.get("candidates") or []
            c_desc = (
                "；".join(
                    f"{c.get('label')} [{c.get('statement')}, score={c.get('label_score')}, periods={c.get('matched_periods')}]"
                    for c in cands[:3]
                )
                if cands
                else "无候选"
            )
            note_part = f"（{r['note']}）" if r.get("note") else ""
            lines.append(f"- **[{r['status']}]** `{r['row_key']}` ({r['role']}){note_part} → {c_desc}")
    else:
        lines.append("（无）")
    lines.append("")

    # Reuse checks: row renames/deletions, stale mappings, basis/restatement changes
    if row_change_items:
        lines.append(f"## 模型行改名或删除（{len(row_change_items)}）")
        for rc in row_change_items:
            lines.append(f"- `{rc['row_key']}`：{rc['detail']}")
        lines.append("")

    if stale_items:
        lines.append(f"## 失效映射（stale，{len(stale_items)}）")
        for si in stale_items:
            cand_s = ", ".join(c.get("label", "") for c in (si.get("candidates") or [])[:3]) or "无新候选"
            lines.append(f"- `{si['row_key']}`：原披露科目在最新快照中未找到；新候选：{cand_s}")
        lines.append("")

    lines.append(f"## 口径变化（{len(basis_changes)}）")
    if basis_changes:
        lines.append("| 模型行 | 期间 | 模型现有值 | 披露值（模型单位） | 相对差异 | 说明 |")
        lines.append("| --- | --- | ---: | ---: | ---: | --- |")
        for bc in basis_changes:
            lines.append(
                f"| {bc['label']} (`{bc['row_key']}`) | {bc['period']} ({bc['period_end']}) | "
                f"{bc['model_value']:g} | {bc['disclosed_value']:g} | {bc['rel_diff'] * 100:.2f}% | {bc['reason']} |"
            )
    else:
        lines.append("（无）")
    lines.append("")

    lines.append(f"## 披露了但模型没有对应行（{len(unmatched_disclosed)}）")
    if unmatched_disclosed:
        lines.append("| 报表 | 披露科目 | 维度 | 类型 | 币种 | 最新期间 | 最新值 |")
        lines.append("| --- | --- | --- | --- | --- | --- | ---: |")
        for u in unmatched_disclosed[:60]:
            lines.append(
                f"| {u['statement']} | {u['label']} | {u['dimension'] or '-'} | "
                f"{u['value_kind']} | {u['currency'] or '-'} | {u['latest_period']} | {u['latest_value']:g} |"
            )
        if len(unmatched_disclosed) > 60:
            lines.append(f"\n*（共 {len(unmatched_disclosed)} 项，此处仅展示前 60 项）*")
    else:
        lines.append("（无）")
    lines.append("")

    if warnings:
        lines.append("## 提示与警告")
        for w in warnings:
            lines.append(f"- {w}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def build_mapping(
    *,
    workspace_dir: Path,
    ticker: str,
    fingerprint: dict[str, Any],
    snapshots_args: list[str] | None = None,
    mapping_path: Path | None = None,
) -> dict[str, Any]:
    """Build or update line-item mapping for ``ticker`` (§3.4 & §4.2–§4.5)."""
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import model_basis  # lazy local import so top-level remains stdlib-only

    tk = str(ticker or "").strip().upper()
    if not tk:
        raise ValueError("ticker must be non-empty")

    loaded_snapshots, warnings = _load_snapshots(
        workspace_dir=workspace_dir,
        ticker=tk,
        snapshots_args=snapshots_args,
    )
    if not loaded_snapshots:
        no_snap_lines = [
            f"# Actuals Line-Item Mapping Report ({tk})",
            "",
            "## 摘要",
            "- 暂无披露快照，未做映射。",
            "",
        ]
        if warnings:
            no_snap_lines.append("## 提示与警告")
            for w in warnings:
                no_snap_lines.append(f"- {w}")
            no_snap_lines.append("")
        return {
            "skipped": True,
            "reason": "no_snapshots",
            "mapping": None,
            "report_md": "\n".join(no_snap_lines).rstrip() + "\n",
            "row_changes": [],
            "stale_rows": [],
            "basis_changes": [],
            "unmatched_disclosed": [],
            "warnings": warnings,
        }

    # Determine snapshot-level FYE month
    snap_fyes = [
        int(s["data"]["fiscal_year_end_month"])
        for s in loaded_snapshots
        if isinstance(s["data"].get("fiscal_year_end_month"), int)
        and 1 <= int(s["data"]["fiscal_year_end_month"]) <= 12
    ]
    snapshot_fye: int | None = snap_fyes[-1] if snap_fyes else None

    candidates = _build_logical_candidates(loaded_snapshots)
    latest_only_candidates = _build_logical_candidates([loaded_snapshots[-1]])

    # Load existing mapping file if present (for §4.5 reuse, manual overrides & pending_cells preservation)
    eff_mapping_path = mapping_path or default_mapping_path(workspace_dir, tk)
    existing_rows_by_key: dict[str, dict[str, Any]] = {}
    existing_row_order: list[str] = []
    prev_pending_cells: list[str] = []
    if eff_mapping_path.is_file():
        try:
            prev_doc = _load_json_file(eff_mapping_path)
            if isinstance(prev_doc, dict) and isinstance(prev_doc.get("rows"), list):
                for pr in prev_doc["rows"]:
                    if isinstance(pr, dict) and pr.get("row_key"):
                        rk = str(pr["row_key"])
                        existing_rows_by_key[rk] = pr
                        existing_row_order.append(rk)
            if isinstance(prev_doc, dict) and isinstance(prev_doc.get("pending_cells"), list):
                prev_pending_cells = sorted(
                    {str(c).strip() for c in prev_doc["pending_cells"] if isinstance(c, str) and str(c).strip()}
                )
        except Exception as exc:
            warnings.append(f"{_rel_workspace_path(eff_mapping_path, workspace_dir)}: failed to read existing mapping ({exc}); rebuilding fresh")

    target_sheets = _select_model_sheets(fingerprint, tk)
    if not target_sheets:
        warnings.append("no financial model sheets with period columns found in fingerprint")

    sheet_basis_out: dict[str, dict[str, Any]] = {}
    sheet_basis_notes: dict[str, str] = {}
    sheet_resolved_meta: dict[str, dict[str, Any]] = {}
    sheet_rows_by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    all_fp_rows: list[dict[str, Any]] = []
    sheet_currencies: set[str] = set()
    doc_fye: int | None = snapshot_fye
    doc_pct_storage = "fraction"

    for sname in target_sheets:
        try:
            sh_data = (fingerprint.get("sheets") or {}).get(sname) or {}
            p_axis = sh_data.get("period_axis") or {}
            resolved = model_basis.resolve_model_basis(workspace_dir, tk, sname, fingerprint)
            hdr_fy_explicit = bool(p_axis.get("fiscal_year_end_explicit"))

            # Resolve effective FYE month: explicitly declared > explicit header > snapshot FYE > default 12
            explicit_decl_fye = _get_explicitly_declared_fye(workspace_dir, tk, sheet=sname)
            fye_known = False
            if explicit_decl_fye is not None:
                eff_fye = explicit_decl_fye
                fye_known = True
            elif hdr_fy_explicit and p_axis.get("fiscal_year_end_month"):
                eff_fye = int(p_axis["fiscal_year_end_month"])
                fye_known = True
            elif snapshot_fye is not None:
                eff_fye = snapshot_fye
                fye_known = True
            else:
                eff_fye = int(resolved.get("fiscal_year_end_month") or 12)
            if fye_known:
                doc_fye = eff_fye

            if resolved.get("percent_storage"):
                doc_pct_storage = str(resolved["percent_storage"])

            cols = _extract_sheet_columns(sh_data, eff_fye, sheet_name=sname, warnings=warnings)
            actual_cols = [c for c in cols if not c["is_forecast"]]
            mrows = _extract_model_rows(sname, sh_data, actual_cols, doc_pct_storage, warnings=warnings)

            eff_ccy: str | None = resolved.get("currency")
            eff_scale: int | float | None = resolved.get("unit_scale")

            if resolved["status"] == "declared":
                # Preserve exact confirmed_by & evidence stored in model_basis so repeated runs are byte-for-byte identical
                stored_mb_entry: dict[str, Any] = {}
                try:
                    mb_path = model_basis.mapping_file_path(workspace_dir, tk)
                    if mb_path.is_file():
                        mb_doc = _load_json_file(mb_path)
                        mb_sheets = ((mb_doc.get("model_basis") or {}).get("sheets") or {}) if isinstance(mb_doc, dict) else {}
                        if isinstance(mb_sheets, dict):
                            _, found_entry = model_basis._find_sheet_entry(mb_sheets, sname)
                            if isinstance(found_entry, dict):
                                stored_mb_entry = found_entry
                except Exception:
                    stored_mb_entry = {}
                sheet_basis_out[sname] = {
                    "currency": eff_ccy,
                    "unit_scale": eff_scale,
                    "status": "confirmed",
                    "confirmed_by": stored_mb_entry.get("confirmed_by") or "declared",
                    "evidence": stored_mb_entry["evidence"] if "evidence" in stored_mb_entry else (resolved.get("detail") or ""),
                }
                sheet_basis_notes[sname] = resolved.get("detail") or "沿用已有 model_basis 声明"
            elif resolved["status"] == "header":
                sheet_basis_out[sname] = {
                    "currency": eff_ccy,
                    "unit_scale": eff_scale,
                    "status": "confirmed",
                    "confirmed_by": "header",
                    "evidence": resolved.get("detail") or "",
                }
                sheet_basis_notes[sname] = resolved.get("detail") or "表头文字解析"
            elif resolved["status"] == "conflict":
                sheet_basis_out[sname] = {
                    "currency": None,
                    "unit_scale": None,
                    "status": "proposed",
                    "confirmed_by": None,
                    "evidence": resolved.get("detail") or "",
                }
                sheet_basis_notes[sname] = resolved.get("detail") or "声明与表头冲突"
                warnings.append(f"sheet {sname}: {resolved.get('detail')}")
            else:
                # §3.4: unknown -> attempt unit inference from historical values vs snapshot facts
                inferred = _infer_sheet_unit_basis(
                    sheet=sname,
                    model_rows=mrows,
                    candidates=candidates,
                )
                if inferred["unique"] and inferred["currency"] and inferred["unit_scale"]:
                    eff_ccy = str(inferred["currency"])
                    eff_scale = inferred["unit_scale"]
                    try:
                        model_basis.record_inferred_model_basis(
                            workspace_dir=workspace_dir,
                            ticker=tk,
                            sheet=sname,
                            currency=eff_ccy,
                            unit_scale=eff_scale,
                            evidence=inferred["evidence"],
                            fiscal_year_end_month=(eff_fye if fye_known else None),
                            percent_storage=doc_pct_storage,
                        )
                    except Exception as exc:
                        warnings.append(f"sheet {sname}: failed to persist inferred model_basis ({exc})")
                    sheet_basis_out[sname] = {
                        "currency": eff_ccy,
                        "unit_scale": eff_scale,
                        "status": "confirmed",
                        "confirmed_by": "value_match",
                        "evidence": inferred["evidence"],
                    }
                    sheet_basis_notes[sname] = inferred["reason"]
                else:
                    sheet_basis_out[sname] = {
                        "currency": inferred.get("currency"),
                        "unit_scale": inferred.get("unit_scale"),
                        "status": "proposed",
                        "confirmed_by": None,
                        "evidence": inferred.get("evidence") or [],
                    }
                    sheet_basis_notes[sname] = inferred["reason"]

            if eff_ccy:
                sheet_currencies.add(eff_ccy)

            sheet_resolved_meta[sname] = {
                "currency": eff_ccy,
                "unit_scale": eff_scale,
                "fye_month": eff_fye,
            }
            for mr in mrows:
                sheet_rows_by_key[mr["row_key"]].append(mr)
                all_fp_rows.append(mr)
        except Exception as exc:
            warnings.append(f"sheet {sname}: skipped due to error ({exc})")

    # Build final row list with §4.5 reuse & change detection
    final_rows: list[dict[str, Any]] = []
    handled_fp_row_ids: set[tuple[str, int]] = set()
    no_auto_confirm_row_ids: set[tuple[str, int]] = set()
    fp_rows_by_sheet_hint: dict[tuple[str, int], dict[str, Any]] = {
        (mr["sheet"], mr["row_hint"]): mr for mr in all_fp_rows
    }
    row_change_items: list[dict[str, Any]] = []
    stale_items: list[dict[str, Any]] = []
    basis_changes: list[dict[str, Any]] = []

    def _stale_candidates_from_latest(mr_obj: dict[str, Any], sh_m: dict[str, Any]) -> list[dict[str, Any]]:
        fresh = _match_model_row(
            mrow=mr_obj,
            candidates=latest_only_candidates,
            sheet_currency=sh_m.get("currency"),
            sheet_scale=sh_m.get("unit_scale"),
        )
        if fresh.get("status") == "confirmed" and fresh.get("sources"):
            return [
                {
                    "label": fresh["label"],
                    "sources": fresh["sources"],
                    "matched_periods": (fresh.get("match_evidence") or {}).get("periods") or [],
                    "sign": fresh.get("sign"),
                }
            ]
        return list(fresh.get("candidates") or [])

    # 1. Re-evaluate existing preserved/confirmed/stale rows first (in deterministic order)
    for rk in existing_row_order:
        prev_row = existing_rows_by_key[rk]
        prev_status = str(prev_row.get("status") or "").strip().lower()
        prev_by = str(prev_row.get("confirmed_by") or "").strip().lower()
        fp_matches = sheet_rows_by_key.get(rk) or []
        prev_sheet = str(prev_row.get("sheet") or "")
        prev_hint_raw = prev_row.get("row_hint")
        prev_hint: int | None = int(prev_hint_raw) if isinstance(prev_hint_raw, int) and not isinstance(prev_hint_raw, bool) else None

        # Preserve manual overrides verbatim REGARDLESS of status (`skip` or `confirmed_by in ("agent", "analyst")`)
        if prev_status == "skip" or prev_by in ("agent", "analyst"):
            kept = dict(prev_row)
            sh_meta = sheet_resolved_meta.get(prev_sheet, {})
            matched_mr: dict[str, Any] | None = None
            if len(fp_matches) == 1:
                matched_mr = fp_matches[0]
                kept["row_hint"] = matched_mr["row_hint"]
                handled_fp_row_ids.add((matched_mr["sheet"], matched_mr["row_hint"]))
            elif len(fp_matches) > 1:
                for fm in fp_matches:
                    handled_fp_row_ids.add((fm["sheet"], fm["row_hint"]))
            elif prev_hint is not None and (prev_sheet, prev_hint) in fp_rows_by_sheet_hint:
                # Row renamed at same row_hint -> still occupied by manual record; never auto-confirm it
                handled_fp_row_ids.add((prev_sheet, prev_hint))
                row_change_items.append(
                    {
                        "row_key": rk,
                        "detail": (
                            f"手工记录（status={prev_status}, confirmed_by={prev_by or '-'}）按原 row_key 未找到，"
                            f"已按 row_hint={prev_hint} 占位保留原状态，不再自动确认该行"
                        ),
                    }
                )
            elif prev_by in ("agent", "analyst"):
                row_change_items.append(
                    {
                        "row_key": rk,
                        "detail": (
                            f"手工记录（status={prev_status}, confirmed_by={prev_by}）在新指纹中未找到匹配行；"
                            "已按规则保留原状态，请核对模型行名"
                        ),
                    }
                )

            # Read-only Check 3 for manually confirmed rows (never alters status/confirmed_by/note)
            if prev_status == "confirmed" and matched_mr is not None and kept.get("sources"):
                mfacts, _ = _collect_facts_for_sources(
                    kept["sources"],
                    loaded_snapshots,
                    sh_meta.get("currency"),
                )
                if mfacts:
                    discs = _check_comparable_period_discrepancies(
                        row_rec=kept,
                        mrow=matched_mr,
                        matched_facts=mfacts,
                        sheet_scale=sh_meta.get("unit_scale"),
                    )
                    basis_changes.extend(discs)

            final_rows.append(kept)
            continue

        # Previously stale rows STAY stale (never bounce back to confirmed from older snapshots)
        if prev_status == "stale":
            kept = dict(prev_row)
            sh_meta = sheet_resolved_meta.get(prev_sheet, {})
            if len(fp_matches) == 1:
                mr = fp_matches[0]
                kept["row_hint"] = mr["row_hint"]
                handled_fp_row_ids.add((mr["sheet"], mr["row_hint"]))
                new_cands = _stale_candidates_from_latest(mr, sh_meta)
                kept["candidates"] = new_cands
            else:
                if prev_hint is not None and (prev_sheet, prev_hint) in fp_rows_by_sheet_hint:
                    no_auto_confirm_row_ids.add((prev_sheet, prev_hint))
                new_cands = list(kept.get("candidates") or [])
            kept["status"] = "stale"
            kept["confirmed_by"] = None
            stale_items.append({"row_key": rk, "candidates": new_cands})
            final_rows.append(kept)
            continue

        # Auto-confirmed rows (`confirmed_by == "value_match"` or other non-manual confirmed)
        if prev_status == "confirmed":
            kept = dict(prev_row)
            sh_meta = sheet_resolved_meta.get(prev_sheet, {})

            # Check 1: model row renamed/deleted or duplicated -> ambiguous
            if len(fp_matches) != 1:
                kept["status"] = "ambiguous"
                kept["confirmed_by"] = None
                detail = (
                    "新指纹中未找到该行（可能已改名或删除）"
                    if len(fp_matches) == 0
                    else f"新指纹中按 row_key 匹配到多行（{len(fp_matches)} 行）"
                )
                kept["note"] = detail
                row_change_items.append({"row_key": rk, "detail": detail})
                # Prevent auto-confirming a renamed row sitting at the same row_hint
                if len(fp_matches) == 0 and prev_hint is not None and (prev_sheet, prev_hint) in fp_rows_by_sheet_hint:
                    no_auto_confirm_row_ids.add((prev_sheet, prev_hint))
                elif len(fp_matches) > 1:
                    for fm in fp_matches:
                        no_auto_confirm_row_ids.add((fm["sheet"], fm["row_hint"]))
                final_rows.append(kept)
                continue

            mr = fp_matches[0]
            kept["row_hint"] = mr["row_hint"]
            handled_fp_row_ids.add((mr["sheet"], mr["row_hint"]))

            # Check 2: disclosure source missing in latest snapshot -> stale + re-find candidates from latest snapshot
            mfacts, found_in_latest = _collect_facts_for_sources(
                kept.get("sources") or [],
                loaded_snapshots,
                sh_meta.get("currency"),
            )
            if not found_in_latest:
                new_cands = _stale_candidates_from_latest(mr, sh_meta)
                kept["status"] = "stale"
                kept["confirmed_by"] = None
                kept["candidates"] = new_cands
                kept["note"] = "原披露科目在最新快照中未找到，已重新列出候选"
                stale_items.append({"row_key": rk, "candidates": new_cands})
                final_rows.append(kept)
                continue

            # Check 3: always detect comparable-period discrepancies (sign-aware) or restated=true for 口径变化 report
            discs = _check_comparable_period_discrepancies(
                row_rec=kept,
                mrow=mr,
                matched_facts=mfacts,
                sheet_scale=sh_meta.get("unit_scale"),
            )
            if discs:
                basis_changes.extend(discs)

            # Unified reuse rule for auto-confirmed (`value_match`) rows:
            # recompute against current snapshots; keep `confirmed` ONLY when recomputation is still
            # `confirmed` with the same source (and latest snapshot introduces no conflict); otherwise
            # downgrade to `proposed` listing recomputed candidates. Manual `agent`/`analyst`/`skip`
            # rows never enter this branch.
            def _src_id_key(sref: dict[str, Any]) -> tuple[Any, ...]:
                kind = str(sref.get("kind") or "")
                if kind == "xbrl":
                    return ("xbrl", str(sref.get("concept") or ""), sref.get("dimension") or None)
                return (
                    "table",
                    str(sref.get("source_file") or ""),
                    str(sref.get("document_type") or ""),
                    str(sref.get("table") or "").strip(),
                    sref.get("table_index"),
                    str(sref.get("statement") or ""),
                    _normalize_label_for_match(str(sref.get("label") or "")),
                    sref.get("dimension") or None,
                )

            def _sources_same(prev_s: list[dict[str, Any]], new_s: list[dict[str, Any]]) -> bool:
                pk = {_src_id_key(s) for s in prev_s if isinstance(s, dict)}
                nk = {_src_id_key(s) for s in new_s if isinstance(s, dict)}
                return bool(pk and nk and (pk <= nk or nk <= pk))

            def _cands_from_recheck(rec_obj: dict[str, Any]) -> list[dict[str, Any]]:
                cands = list(rec_obj.get("candidates") or [])
                if cands:
                    return cands
                srcs = list(rec_obj.get("sources") or [])
                if srcs:
                    s0 = srcs[0] if isinstance(srcs[0], dict) else {}
                    lbl0 = str(s0.get("label") or s0.get("concept") or mr["label"])
                    return [
                        {
                            "label": lbl0,
                            "sources": srcs,
                            "matched_periods": (rec_obj.get("match_evidence") or {}).get("periods") or [],
                            "sign": rec_obj.get("sign"),
                        }
                    ]
                return []

            recheck_all = _match_model_row(
                mrow=mr,
                candidates=candidates,
                sheet_currency=sh_meta.get("currency"),
                sheet_scale=sh_meta.get("unit_scale"),
            )
            recheck_latest = _match_model_row(
                mrow=mr,
                candidates=latest_only_candidates,
                sheet_currency=sh_meta.get("currency"),
                sheet_scale=sh_meta.get("unit_scale"),
            )
            prev_srcs = list(kept.get("sources") or [])
            same_confirmed_all = (
                recheck_all.get("status") == "confirmed"
                and _sources_same(prev_srcs, recheck_all.get("sources") or [])
            )
            latest_conflict = recheck_latest.get("status") == "ambiguous" or (
                recheck_latest.get("status") == "confirmed"
                and not _sources_same(prev_srcs, recheck_latest.get("sources") or [])
            )
            if not (same_confirmed_all and not latest_conflict):
                recheck_cands = (
                    _cands_from_recheck(recheck_latest)
                    if latest_conflict
                    else (_cands_from_recheck(recheck_all) or _cands_from_recheck(recheck_latest))
                )
                kept["status"] = "proposed"
                kept["confirmed_by"] = None
                kept["sources"] = []
                kept["match_evidence"] = None
                kept["candidates"] = recheck_cands
                note_parts: list[str] = []
                if discs:
                    note_parts.append("可比期披露值与模型不一致")
                note_parts.append("复用重算未保持原来源唯一确认，降级为 proposed")
                kept["note"] = "；".join(note_parts)
                final_rows.append(kept)
                continue

            if discs:
                marker = "可比期披露值与模型不一致"
                cur_note = str(kept.get("note") or "").strip()
                if marker not in cur_note:
                    kept["note"] = f"{cur_note}；{marker}" if cur_note else marker

            final_rows.append(kept)
            continue

        # Non-confirmed, non-manual, non-stale historical rows (`proposed`/`ambiguous`/`unmapped`) are re-evaluated fresh below.

    # 2. Evaluate all remaining rows from the new fingerprint
    for mr in all_fp_rows:
        if (mr["sheet"], mr["row_hint"]) in handled_fp_row_ids:
            continue
        sh_meta = sheet_resolved_meta.get(mr["sheet"], {})
        try:
            rec = _match_model_row(
                mrow=mr,
                candidates=candidates,
                sheet_currency=sh_meta.get("currency"),
                sheet_scale=sh_meta.get("unit_scale"),
            )
        except Exception as exc:
            warnings.append(f"row {mr['row_key']}: skipped due to error ({exc})")
            rec = {
                "row_key": mr["row_key"],
                "sheet": mr["sheet"],
                "section": mr["section"],
                "label": mr["label"],
                "row_hint": mr["row_hint"],
                "row_type": mr["row_type"],
                "role": mr["role"],
                "value_kind": mr["value_kind"],
                "scale": None,
                "sign": None,
                "percent_storage": mr["percent_storage"],
                "sources": [],
                "status": "unmapped",
                "confirmed_by": None,
                "match_evidence": None,
                "last_filled_period": None,
                "note": f"error: {exc}",
            }
        # If this row_hint collided with a renamed/duplicated previously confirmed row, cap at proposed (never auto-confirm)
        if (mr["sheet"], mr["row_hint"]) in no_auto_confirm_row_ids and rec.get("status") == "confirmed":
            rec["candidates"] = [
                {
                    "label": rec["label"],
                    "sources": rec.get("sources") or [],
                    "matched_periods": (rec.get("match_evidence") or {}).get("periods") or [],
                    "sign": rec.get("sign"),
                }
            ]
            rec["sources"] = []
            rec["status"] = "proposed"
            rec["confirmed_by"] = None
            rec["match_evidence"] = None
            rec["note"] = "原同行位置存在改名或失效的已确认记录，待人工确认，不自动确认"
        # Also run Check 3 for freshly confirmed rows (to catch XBRL restated=true flags on first run)
        if rec.get("status") == "confirmed" and rec.get("sources"):
            mfacts, _ = _collect_facts_for_sources(
                rec["sources"],
                loaded_snapshots,
                sh_meta.get("currency"),
            )
            discs = _check_comparable_period_discrepancies(
                row_rec=rec,
                mrow=mr,
                matched_facts=mfacts,
                sheet_scale=sh_meta.get("unit_scale"),
            )
            if discs:
                basis_changes.extend(discs)
                marker = "可比期披露值与模型不一致"
                if marker not in str(rec.get("note") or ""):
                    rec["note"] = marker
        final_rows.append(rec)

    # Sort final rows cleanly by sheet order then row_hint (keeping renamed/deleted ambiguous rows at end of their sheet)
    sheet_idx_map = {s: i for i, s in enumerate(target_sheets)}
    # A row that is not confirmed must not carry fill sources: a later fill step
    # reads `sources` only from confirmed rows, but keep the old ones for the report.
    for rec in final_rows:
        if rec.get("status") != "confirmed" and rec.get("confirmed_by") not in ("agent", "analyst") and rec.get("sources"):
            if rec.get("status") != "skip":
                rec["previous_sources"] = rec["sources"]
                rec["sources"] = []
    final_rows.sort(
        key=lambda r: (
            sheet_idx_map.get(str(r.get("sheet") or ""), 999),
            int(r.get("row_hint") or 10**6),
            str(r.get("row_key") or ""),
        )
    )

    unmatched_disclosed = _collect_unmatched_disclosed_items(
        candidates=candidates,
        mapped_rows=final_rows,
        sheet_currencies=sheet_currencies,
    )

    mapping_doc: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ticker": tk,
        "model_basis": {
            "fiscal_year_end_month": doc_fye,
            "percent_storage": doc_pct_storage,
            "sheets": sheet_basis_out,
        },
        "rows": final_rows,
    }
    if prev_pending_cells:
        mapping_doc["pending_cells"] = prev_pending_cells

    report_md = _render_mapping_report(
        ticker=tk,
        mapping_doc=mapping_doc,
        snapshot_rels=[s["rel_path"] for s in loaded_snapshots],
        sheet_basis_notes=sheet_basis_notes,
        row_change_items=row_change_items,
        stale_items=stale_items,
        basis_changes=basis_changes,
        unmatched_disclosed=unmatched_disclosed,
        warnings=warnings,
    )

    return {
        "mapping": mapping_doc,
        "report_md": report_md,
        "row_changes": row_change_items,
        "stale_rows": stale_items,
        "basis_changes": basis_changes,
        "unmatched_disclosed": unmatched_disclosed,
        "warnings": warnings,
    }


def _load_fingerprint_for_map(
    *,
    fingerprint_path: str | None,
    model_path: str | None,
    ticker: str,
) -> dict[str, Any]:
    if fingerprint_path:
        fp_p = Path(fingerprint_path).expanduser().resolve()
        if not fp_p.is_file():
            raise FileNotFoundError(f"Fingerprint file not found: {fp_p}")
        raw = _load_json_file(fp_p)
        if not isinstance(raw, dict):
            raise ValueError(f"Fingerprint JSON must be an object: {fp_p}")
        return raw
    if model_path:
        mp = Path(model_path).expanduser().resolve()
        if not mp.is_file():
            raise FileNotFoundError(f"Model workbook not found: {mp}")
        scripts_dir = Path(__file__).resolve().parent
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        import model_fingerprint  # lazy local import

        return model_fingerprint.build_fingerprint(mp, ticker=ticker)
    raise ValueError("Either --fingerprint or --model must be provided")


def _cmd_map(args: argparse.Namespace) -> int:
    workspace_dir = Path(args.workspace_dir).expanduser().resolve()
    out_path = Path(args.out).expanduser().resolve() if args.out else default_mapping_path(workspace_dir, args.ticker)
    if args.report:
        rep_path = Path(args.report).expanduser()
        if not rep_path.is_absolute():
            rep_path = (workspace_dir / rep_path).resolve()
    else:
        rep_path = default_mapping_report_path(workspace_dir, args.ticker)

    try:
        fp = _load_fingerprint_for_map(
            fingerprint_path=args.fingerprint,
            model_path=args.model,
            ticker=args.ticker,
        )
        result = build_mapping(
            workspace_dir=workspace_dir,
            ticker=args.ticker,
            fingerprint=fp,
            snapshots_args=args.snapshots or None,
            mapping_path=out_path,
        )
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    rep_path.parent.mkdir(parents=True, exist_ok=True)
    rep_path.write_text(result["report_md"], encoding="utf-8")
    report_rel = _rel_workspace_path(rep_path, workspace_dir)

    if result.get("skipped"):
        summary = {
            "ok": True,
            "skipped": True,
            "reason": result.get("reason") or "no_snapshots",
            "mapping_path": _rel_workspace_path(out_path, workspace_dir) if out_path.is_file() else None,
            "report_path": report_rel,
            "ticker": str(args.ticker or "").strip().upper(),
            "rows": 0,
            "warnings": len(result["warnings"]),
        }
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    out_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(result["mapping"], indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    tmp_path = out_path.with_name(f".{out_path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(rendered, encoding="utf-8")
    os.replace(tmp_path, out_path)

    status_counts: dict[str, int] = {
        "confirmed": 0,
        "proposed": 0,
        "ambiguous": 0,
        "unmapped": 0,
        "stale": 0,
        "skip": 0,
    }
    for r in result["mapping"]["rows"]:
        st = str(r.get("status") or "unmapped")
        status_counts[st] = status_counts.get(st, 0) + 1

    summary = {
        "ok": True,
        "mapping_path": _rel_workspace_path(out_path, workspace_dir),
        "report_path": report_rel,
        "ticker": result["mapping"]["ticker"],
        "rows": len(result["mapping"]["rows"]),
        "status_counts": status_counts,
        "basis_changes": len(result["basis_changes"]),
        "stale_rows": len(result["stale_rows"]),
        "row_changes": len(result["row_changes"]),
        "unmatched_disclosed": len(result["unmatched_disclosed"]),
        "warnings": len(result["warnings"]),
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0


# ---------------------------------------------------------------------------
# P2 Step 4: Edit plan (`plan`), subtotal check (`verify`), freshness (`status`)
# ---------------------------------------------------------------------------


def _col_index_to_letter(col_idx: int) -> str:
    """Convert 1-based Excel column index to column letter (pure stdlib)."""
    n = int(col_idx)
    if n <= 0:
        raise ValueError(f"column index must be >= 1, got {col_idx}")
    chars: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _date_to_fiscal_period(end_d: date, kind: str, fye_month: int) -> str:
    """Format a period end date as canonical fiscal period ``FY2026Q3`` or ``FY2025``."""
    eff_y, eff_m = _effective_year_month(end_d)
    fy = eff_y if eff_m <= fye_month else eff_y + 1
    if kind == "annual":
        return f"FY{fy}"
    elapsed = (eff_m - fye_month - 1) % 12 + 1
    fq = (elapsed - 1) // 3 + 1
    return f"FY{fy}Q{fq}"


def _expand_short_year(raw: str) -> int:
    v = int(raw)
    if len(raw) == 4:
        return v
    return 2000 + v if v <= 79 else 1900 + v


def _parse_single_period_token(raw_tok: str) -> dict[str, Any] | None:
    """Parse one period token such as ``FY2026Q3``, ``3Q26``, ``2QFY27``, ``FY2025``, ``2025``."""
    tok = _clean_ws(str(raw_tok or "")).rstrip("EeFfPp").strip()
    if not tok:
        return None
    m = re.fullmatch(r"(FY|CY)?\s*'?(\d{2}|\d{4})\s*[-/\s]?Q([1-4])", tok, re.IGNORECASE)
    if m:
        prefix = (m.group(1) or "").upper()
        return {
            "kind": "quarter",
            "year": _expand_short_year(m.group(2)),
            "quarter": int(m.group(3)),
            "is_fiscal": prefix == "FY",
            "is_calendar": prefix == "CY",
            "raw": tok,
        }
    m = re.fullmatch(r"([1-4])Q\s*FY\s*'?(\d{2}|\d{4})", tok, re.IGNORECASE)
    if m:
        return {
            "kind": "quarter",
            "year": _expand_short_year(m.group(2)),
            "quarter": int(m.group(1)),
            "is_fiscal": True,
            "is_calendar": False,
            "raw": tok,
        }
    m = re.fullmatch(r"FQ\s*([1-4])\s*[-/\s]?(?:FY)?\s*'?(\d{2}|\d{4})", tok, re.IGNORECASE)
    if m:
        return {
            "kind": "quarter",
            "year": _expand_short_year(m.group(2)),
            "quarter": int(m.group(1)),
            "is_fiscal": True,
            "is_calendar": False,
            "raw": tok,
        }
    m = re.fullmatch(r"([1-4])Q\s*['\-/\s]?(\d{2}|\d{4})", tok, re.IGNORECASE)
    if m:
        return {
            "kind": "quarter",
            "year": _expand_short_year(m.group(2)),
            "quarter": int(m.group(1)),
            "is_fiscal": False,
            "is_calendar": False,
            "raw": tok,
        }
    m = re.fullmatch(r"Q([1-4])\s*['\-/\s]?(FY|CY)?\s*'?(\d{2}|\d{4})", tok, re.IGNORECASE)
    if m:
        prefix = (m.group(2) or "").upper()
        return {
            "kind": "quarter",
            "year": _expand_short_year(m.group(3)),
            "quarter": int(m.group(1)),
            "is_fiscal": prefix == "FY",
            "is_calendar": prefix == "CY",
            "raw": tok,
        }
    m = re.fullmatch(r"(FY|CY)?\s*'?((?:19|20)\d{2}|\d{2})", tok, re.IGNORECASE)
    if m:
        prefix = (m.group(1) or "").upper()
        yr_s = m.group(2)
        if len(yr_s) == 2 and not prefix:
            return None
        yr = _expand_short_year(yr_s)
        if 1990 <= yr <= 2100:
            return {
                "kind": "annual",
                "year": yr,
                "quarter": None,
                "is_fiscal": prefix != "CY",
                "is_calendar": prefix == "CY",
                "raw": tok,
            }
    return None


def _period_token_to_range(tok_info: dict[str, Any], fye_month: int, *, force_calendar: bool = False) -> tuple[date, date, str]:
    eff_fye = 12 if force_calendar else fye_month
    yr = int(tok_info["year"])
    if tok_info["kind"] == "annual":
        end_d = _month_last_day(yr, eff_fye)
        start_d = _start_date_for_span(end_d, 12)
        return start_d, end_d, "12M"
    q = int(tok_info["quarter"])
    total_m = yr * 12 + (eff_fye - 1) - (4 - q) * 3
    end_d = _month_last_day(total_m // 12, total_m % 12 + 1)
    start_d = _start_date_for_span(end_d, 3)
    return start_d, end_d, "3M"


def _expand_period_specs(periods_args: list[str], fye_month: int) -> tuple[list[dict[str, Any]], list[str]]:
    """Expand ``--periods`` CLI tokens (single periods and ``start..end`` ranges)."""
    specs: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen_keys: set[tuple[str, date, date]] = set()

    def _add_token(tok_info: dict[str, Any]) -> None:
        use_cal = bool(tok_info.get("is_calendar"))
        s_d, e_d, span = _period_token_to_range(tok_info, fye_month, force_calendar=use_cal)
        alt_range: tuple[date, date, str] | None = None
        if fye_month != 12 and not tok_info.get("is_fiscal") and not tok_info.get("is_calendar"):
            alt_range = _period_token_to_range(tok_info, 12, force_calendar=True)
            if alt_range == (s_d, e_d, span):
                alt_range = None
        key = (tok_info["kind"], s_d, e_d)
        if key in seen_keys:
            return
        seen_keys.add(key)
        canonical = _date_to_fiscal_period(e_d, tok_info["kind"], fye_month)
        specs.append(
            {
                "kind": tok_info["kind"],
                "start_date": s_d,
                "end_date": e_d,
                "span": span,
                "canonical": canonical,
                "raw": tok_info["raw"],
                "alt_range": alt_range,
            }
        )

    raw_items: list[str] = []
    for arg in periods_args or []:
        for part in str(arg or "").split(","):
            p = part.strip()
            if p:
                raw_items.append(p)

    for item in raw_items:
        if ".." in item:
            lhs_s, rhs_s = item.split("..", 1)
            lhs = _parse_single_period_token(lhs_s)
            rhs = _parse_single_period_token(rhs_s)
            if lhs is None or rhs is None or lhs["kind"] != rhs["kind"]:
                warnings.append(f"无法解析期间区间 '{item}'，已跳过")
                continue
            if lhs["kind"] == "annual":
                y0, y1 = int(lhs["year"]), int(rhs["year"])
                if y0 > y1 or (y1 - y0) > 40:
                    warnings.append(f"期间区间 '{item}' 无效，已跳过")
                    continue
                for y in range(y0, y1 + 1):
                    _add_token(
                        {
                            "kind": "annual",
                            "year": y,
                            "quarter": None,
                            "is_fiscal": lhs["is_fiscal"],
                            "is_calendar": lhs["is_calendar"],
                            "raw": f"FY{y}",
                        }
                    )
            else:
                q0 = int(lhs["year"]) * 4 + (int(lhs["quarter"]) - 1)
                q1 = int(rhs["year"]) * 4 + (int(rhs["quarter"]) - 1)
                if q0 > q1 or (q1 - q0) > 80:
                    warnings.append(f"期间区间 '{item}' 无效，已跳过")
                    continue
                for qi in range(q0, q1 + 1):
                    y = qi // 4
                    q = (qi % 4) + 1
                    _add_token(
                        {
                            "kind": "quarter",
                            "year": y,
                            "quarter": q,
                            "is_fiscal": lhs["is_fiscal"],
                            "is_calendar": lhs["is_calendar"],
                            "raw": f"FY{y}Q{q}" if lhs["is_fiscal"] else f"{y}Q{q}",
                        }
                    )
        else:
            tok = _parse_single_period_token(item)
            if tok is None:
                warnings.append(f"无法解析期间 '{item}'，已跳过")
                continue
            _add_token(tok)

    return specs, warnings


def _preindex_snapshots(loaded_snapshots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach ``sources_by_id`` and ``fact_table_indices`` once per loaded snapshot."""
    indexed: list[dict[str, Any]] = []
    for snap_idx, snap_wrap in enumerate(loaded_snapshots):
        sdata = snap_wrap["data"]
        sources_by_id = {
            str(s.get("source_id")): s
            for s in (sdata.get("sources") or [])
            if isinstance(s, dict) and s.get("source_id")
        }
        snap_facts = sdata.get("facts") or []
        fact_table_indices = _assign_snapshot_table_indices(snap_facts, sources_by_id)
        indexed.append(
            {
                "snap_idx": snap_idx,
                "path": snap_wrap["path"],
                "rel_path": snap_wrap["rel_path"],
                "period": snap_wrap["period"],
                "data": sdata,
                "sources_by_id": sources_by_id,
                "fact_table_indices": fact_table_indices,
            }
        )
    return indexed


def _get_explicitly_declared_fye(
    workspace_dir: Path,
    ticker: str,
    *,
    sheet: str | None = None,
) -> int | None:
    """Return ``fiscal_year_end_month`` ONLY when explicitly declared on THIS sheet's own ``model_basis`` entry.

    Never returns fallback ``12``, ignores global / other-sheet values, and ignores entries written
    by automatic numeric value-matching inference (``confirmed_by == "value_match"``).
    """
    if not sheet or not str(sheet).strip():
        return None
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import model_basis  # lazy local import

    try:
        mpath = model_basis.mapping_file_path(workspace_dir, ticker)
        doc = model_basis._load_mapping_doc(mpath)
        mb = doc.get("model_basis") if isinstance(doc, dict) and isinstance(doc.get("model_basis"), dict) else {}
        mb_sheets = mb.get("sheets")
        if not isinstance(mb_sheets, dict) or not mb_sheets:
            return None
        _, sh_entry = model_basis._find_sheet_entry(mb_sheets, sheet)
        if not isinstance(sh_entry, dict):
            return None
        if str(sh_entry.get("status") or "confirmed").strip().lower() != "confirmed":
            return None
        if str(sh_entry.get("confirmed_by") or "").strip().lower() == "value_match":
            return None
        raw = sh_entry.get("fiscal_year_end_month")
        if isinstance(raw, int) and not isinstance(raw, bool) and 1 <= raw <= 12:
            return int(raw)
    except Exception:
        pass
    return None


def _collect_facts_for_row_sources_detailed(
    sources: list[dict[str, Any]],
    indexed_snapshots: list[dict[str, Any]],
    sheet_currency: str | None,
    *,
    require_known_currency: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(currency_matched_items, currency_mismatched_items, currency_unknown_items)`` for a row's ``sources``.

    Each item carries ``fact``, ``src_meta``, ``snap_idx``, ``source_order``, ``source_kind``.
    When ``require_known_currency=True``, monetary/per-share facts with missing ``currency`` (or missing
    ``sheet_currency``) are routed to ``currency_unknown_items`` and never to ``matched``.
    """
    if not sources or not indexed_snapshots:
        return [], [], []
    matched: list[dict[str, Any]] = []
    mismatched_ccy: list[dict[str, Any]] = []
    unknown_ccy: list[dict[str, Any]] = []
    sheet_ccy = str(sheet_currency or "").strip().upper() or None

    for snap in indexed_snapshots:
        sources_by_id = snap["sources_by_id"]
        fact_table_indices = snap["fact_table_indices"]
        for fact_pos, fact in enumerate(snap["data"].get("facts") or []):
            if not isinstance(fact, dict):
                continue
            src_meta = sources_by_id.get(str(fact.get("source_id") or ""), {})
            tidx = fact_table_indices[fact_pos]
            for s_order, sref in enumerate(sources):
                if not isinstance(sref, dict):
                    continue
                if _source_ref_matches_fact(
                    sref,
                    fact,
                    src_meta,
                    sheet_ccy,
                    fact_table_index=tidx,
                    require_known_currency=require_known_currency,
                ):
                    matched.append(
                        {
                            "fact": fact,
                            "src_meta": src_meta,
                            "snap_idx": snap["snap_idx"],
                            "snap_rel_path": str(snap.get("rel_path") or snap.get("period") or f"snapshot#{snap['snap_idx']}"),
                            "source_order": s_order,
                            "source_kind": str(sref.get("kind") or src_meta.get("kind") or ""),
                        }
                    )
                    break
                if fact.get("value_kind") in ("money", "per_share") and _source_ref_matches_fact(
                    sref,
                    fact,
                    src_meta,
                    None,
                    fact_table_index=tidx,
                    require_known_currency=False,
                ):
                    fact_ccy = str(fact.get("currency") or "").strip().upper() or None
                    item_rec = {
                        "fact": fact,
                        "src_meta": src_meta,
                        "snap_idx": snap["snap_idx"],
                        "snap_rel_path": str(snap.get("rel_path") or snap.get("period") or f"snapshot#{snap['snap_idx']}"),
                        "source_order": s_order,
                        "source_kind": str(sref.get("kind") or src_meta.get("kind") or ""),
                    }
                    if sheet_ccy and fact_ccy and fact_ccy != sheet_ccy:
                        mismatched_ccy.append(item_rec)
                    else:
                        unknown_ccy.append(item_rec)
                    break
    return matched, mismatched_ccy, unknown_ccy


def _fmt_cite_num(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return f"{int(round(val)):,}"
    s = f"{val:,.4f}".rstrip("0").rstrip(".")
    return s


def _fmt_source_tag(src_meta: dict[str, Any], *, form_override: str | None = None, accn_override: str | None = None) -> str:
    form = str(form_override or src_meta.get("form") or "").strip()
    doc_type = str(src_meta.get("document_type") or "").strip()
    accn = str(accn_override or src_meta.get("accession_no") or "").strip()
    head = f"{form} {doc_type}".strip() if doc_type and doc_type not in form else form
    if not head:
        head = str(src_meta.get("source_id") or Path(str(src_meta.get("path") or "disclosure")).name)
    if accn:
        return f"{head}, acc {accn}"
    return head


def _fmt_period_short(span: str, end_d: date, fye_month: int) -> str:
    eff_y, eff_m = _effective_year_month(end_d)
    fy = eff_y if eff_m <= fye_month else eff_y + 1
    yy = fy % 100
    if span == "12M":
        return f"FY{fy}"
    if span == "9M":
        return f"9M{yy:02d}"
    if span == "6M":
        return f"6M{yy:02d}"
    elapsed = (eff_m - fye_month - 1) % 12 + 1
    fq = (elapsed - 1) // 3 + 1
    return f"{fq}Q{yy:02d}"


def _derivation_recipe(
    target_col: dict[str, Any],
    fye_month: int,
) -> dict[str, Any] | None:
    """Return cumulative subtraction recipe per §5 for Q2/Q3/Q4 or H2, else None."""
    span = target_col["duration_span"]
    end_d: date = target_col["end_date"]
    eff_y, eff_m = _effective_year_month(end_d)
    elapsed = (eff_m - fye_month - 1) % 12 + 1
    fy_start = _start_date_for_span(end_d, elapsed)

    if span == "3M":
        if elapsed == 6:
            q1_end = _start_date_for_span(end_d, 3) - timedelta(days=1)
            return {
                "formula_label": "Q2 = 6M − Q1",
                "min_span": "6M",
                "min_start": fy_start,
                "min_end": end_d,
                "sub_span": "3M",
                "sub_start": fy_start,
                "sub_end": q1_end,
                "prior_quarter_ends": [q1_end],
            }
        if elapsed == 9:
            q2_end = _start_date_for_span(end_d, 3) - timedelta(days=1)
            q1_end = _start_date_for_span(end_d, 6) - timedelta(days=1)
            return {
                "formula_label": "Q3 = 9M − 6M",
                "min_span": "9M",
                "min_start": fy_start,
                "min_end": end_d,
                "sub_span": "6M",
                "sub_start": fy_start,
                "sub_end": q2_end,
                "prior_quarter_ends": [q1_end, q2_end],
            }
        if elapsed == 12:
            q3_end = _start_date_for_span(end_d, 3) - timedelta(days=1)
            q2_end = _start_date_for_span(end_d, 6) - timedelta(days=1)
            q1_end = _start_date_for_span(end_d, 9) - timedelta(days=1)
            return {
                "formula_label": "Q4 = FY − 9M",
                "min_span": "12M",
                "min_start": fy_start,
                "min_end": end_d,
                "sub_span": "9M",
                "sub_start": fy_start,
                "sub_end": q3_end,
                "prior_quarter_ends": [q1_end, q2_end, q3_end],
            }
    if span == "6M" and elapsed == 12:
        h1_end = _start_date_for_span(end_d, 6) - timedelta(days=1)
        return {
            "formula_label": "H2 = FY − H1",
            "min_span": "12M",
            "min_start": fy_start,
            "min_end": end_d,
            "sub_span": "6M",
            "sub_start": fy_start,
            "sub_end": h1_end,
            "prior_quarter_ends": [h1_end],
        }
    return None


def _derivation_formula_from_method(method: str | None, fallback: str | None) -> str:
    m = str(method or "").strip().lower()
    if m == "fy_minus_9m":
        return "Q4 = FY − 9M"
    if m in ("9m_minus_h1", "9m_minus_6m"):
        return "Q3 = 9M − 6M"
    if m in ("h1_minus_q1", "6m_minus_q1"):
        return "Q2 = 6M − Q1"
    if m == "fy_minus_h1":
        return "H2 = FY − H1"
    return fallback or "累计拆单季"


def _compute_row_conversion_params(
    *,
    row_rec: dict[str, Any],
    sheet_scale: int | float | None,
    doc_percent_storage: str,
) -> tuple[float | None, int, str | None, str | None]:
    """Return ``(row_scale_or_none, sign, pct_storage_or_none, error_reason_or_none)``."""
    vkind = str(row_rec.get("value_kind") or "money")
    sign_raw = row_rec.get("sign")
    sign = int(sign_raw) if sign_raw in (1, -1) else 1

    if vkind == "percent":
        scripts_dir = Path(__file__).resolve().parent
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        import model_basis  # lazy local import

        pct_st = model_basis.normalize_percent_storage(
            row_rec.get("percent_storage") or doc_percent_storage
        ) or "fraction"
        return 1.0, sign, pct_st, None

    if vkind == "per_share":
        sc = row_rec.get("scale")
        eff_sc = float(sc) if sc is not None and float(sc) > 0 else 1.0
        return eff_sc, sign, None, None

    if vkind in ("shares", "count"):
        sc = row_rec.get("scale")
        if sc is None or float(sc) <= 0:
            return None, sign, None, f"{vkind} 行缺少量纲（scale），无法换算"
        return float(sc), sign, None, None

    # money
    sc = row_rec.get("scale") if row_rec.get("scale") is not None else sheet_scale
    if sc is None or float(sc) <= 0:
        return None, sign, None, "缺少工作表或行金额量纲（unit_scale），无法换算"
    return float(sc), sign, None, None


def _convert_base_to_model_value(
    base_val: float,
    *,
    value_kind: str,
    row_scale: float,
    sign: int,
    pct_storage: str | None,
) -> float:
    if value_kind == "percent":
        val = (base_val * 100.0 if pct_storage == "points" else base_val) * float(sign)
    else:
        val = (base_val / float(row_scale)) * float(sign)
    out = round(float(val), 6)
    return 0.0 if out == 0.0 else out


def _pick_best_fact_item(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not items:
        return None
    # Prefer earliest source_order (explicit mapping priority), then newest snapshot, then non-derived
    return max(
        items,
        key=lambda it: (-it["source_order"], it["snap_idx"], 0 if it["fact"].get("derived") else 1),
    )


def _build_xbrl_derived_note(
    *,
    fact: dict[str, Any],
    src_meta: dict[str, Any],
    formula_label: str,
    row_scale: float,
    sign: int,
    value_kind: str,
    pct_storage: str | None,
    fye_month: int,
) -> str:
    comps = fact.get("components")
    if isinstance(comps, list) and len(comps) >= 2:
        c0, c1 = comps[0], comps[1]
        v0 = _convert_base_to_model_value(
            float(c0["val"]) * float(fact.get("unit_scale") or 1.0),
            value_kind=value_kind,
            row_scale=row_scale,
            sign=sign,
            pct_storage=pct_storage,
        )
        v1 = _convert_base_to_model_value(
            float(c1["val"]) * float(fact.get("unit_scale") or 1.0),
            value_kind=value_kind,
            row_scale=row_scale,
            sign=sign,
            pct_storage=pct_storage,
        )
        p0_end = _parse_iso_date(c0.get("end"))
        p1_end = _parse_iso_date(c1.get("end"))
        p0_s = str(c0.get("period") or "")
        p1_s = str(c1.get("period") or "")
        if p0_end and (not p0_s or p0_s.endswith("9M") or p0_s.endswith("H1")):
            d0_days = (p0_end - _parse_iso_date(c0.get("start"))).days if _parse_iso_date(c0.get("start")) else 365
            sp0 = _span_from_days(d0_days) or "12M"
            p0_s = _fmt_period_short(sp0, p0_end, fye_month)
        if p1_end and (not p1_s or p1_s.endswith("9M") or p1_s.endswith("H1")):
            d1_days = (p1_end - _parse_iso_date(c1.get("start"))).days if _parse_iso_date(c1.get("start")) else 270
            sp1 = _span_from_days(d1_days) or "9M"
            p1_s = _fmt_period_short(sp1, p1_end, fye_month)
        t0 = _fmt_source_tag(src_meta, form_override=c0.get("form"), accn_override=c0.get("accession_no"))
        t1 = _fmt_source_tag(src_meta, form_override=c1.get("form"), accn_override=c1.get("accession_no"))
        return f"< 披露衍生值 {formula_label}：{p0_s} {_fmt_cite_num(v0)}（{t0}）− {p1_s} {_fmt_cite_num(v1)}（{t1}）"
    tag = _fmt_source_tag(src_meta)
    return f"< 披露衍生值 {formula_label}（{tag}）"


def _normalize_pending_cell_key(ref: str) -> tuple[str, str] | None:
    s = str(ref or "").strip()
    if "!" not in s:
        return None
    sh, cell = s.rsplit("!", 1)
    sh_clean = sh.strip()
    cell_clean = cell.strip().upper()
    if not sh_clean or not cell_clean:
        return None
    return (sh_clean, cell_clean)


def _resolve_value_for_row_period(
    *,
    row_rec: dict[str, Any],
    target_col: dict[str, Any],
    eff_fye: int,
    sheet_currency: str | None,
    sheet_scale: int | float | None,
    doc_percent_storage: str,
    indexed_snapshots: list[dict[str, Any]],
    model_row_actuals: list[dict[str, Any]],
    pending_cells: set[str] | None = None,
) -> dict[str, Any]:
    """Resolve disclosed or derived value for one mapped row and one target column (§5, §6.1)."""
    vkind = str(row_rec.get("value_kind") or "money")
    row_type = str(row_rec.get("row_type") or "flow")
    section = str(row_rec.get("section") or "general")
    label = str(row_rec.get("label") or "")
    row_sheet = str(row_rec.get("sheet") or "").strip()

    pending_key_set: set[tuple[str, str]] = set()
    for p_ref in pending_cells or set():
        pk = _normalize_pending_cell_key(p_ref)
        if pk is not None:
            pending_key_set.add(pk)

    row_scale, sign, pct_storage, conv_err = _compute_row_conversion_params(
        row_rec=row_rec,
        sheet_scale=sheet_scale,
        doc_percent_storage=doc_percent_storage,
    )
    if conv_err is not None or row_scale is None:
        return {"status": "missing_scale", "reason": conv_err or "缺少量纲"}

    is_weighted_shares = _is_weighted_avg_shares_row(vkind, section, label)
    is_instant = row_type == "ending_balance" and not is_weighted_shares and vkind not in ("per_share", "percent")
    is_direct_only = (
        row_type in ("eps", "average", "dedup_kpi", "ratio")
        or vkind in ("per_share", "percent")
        or is_weighted_shares
    )

    if vkind in ("money", "per_share") and not (sheet_currency and str(sheet_currency).strip()):
        return {"status": "currency_unknown", "reason": "模型工作表币种未知，金额/每股行不写入，列入待定"}

    matched, mismatched_ccy, unknown_ccy = _collect_facts_for_row_sources_detailed(
        row_rec.get("sources") or [],
        indexed_snapshots,
        sheet_currency,
        require_known_currency=True,
    )

    t_start: date = target_col["start_date"]
    t_end: date = target_col["end_date"]
    t_span: str = target_col["duration_span"]
    t_ptype = "instant" if is_instant else "duration"
    sheet_ccy_u = str(sheet_currency or "").strip().upper() or None

    def _matches_target(item: dict[str, Any], *, allow_derived: bool) -> bool:
        fact = item["fact"]
        if not allow_derived and fact.get("derived"):
            return False
        fp = fact.get("period")
        if not isinstance(fp, dict):
            return False
        return _period_matches(t_ptype, None if is_instant else t_start, t_end, "instant" if is_instant else t_span, fp)

    def _matches_span(item: dict[str, Any], want_start: date, want_end: date, want_span: str) -> bool:
        fact = item["fact"]
        if fact.get("derived"):
            return False
        fp = fact.get("period")
        if not isinstance(fp, dict):
            return False
        return _period_matches("duration", want_start, want_end, want_span, fp)

    def _fact_currency_ok(fact: dict[str, Any]) -> bool:
        if vkind not in ("money", "per_share"):
            return True
        fccy = str(fact.get("currency") or "").strip().upper() or None
        return bool(sheet_ccy_u and fccy and fccy == sheet_ccy_u)

    def _item_snap_label(item: dict[str, Any]) -> str:
        rel = str(item.get("snap_rel_path") or "").strip()
        if rel:
            return Path(rel).name
        return f"snapshot#{item.get('snap_idx', 0)}"

    def _make_direct_ok(item: dict[str, Any]) -> dict[str, Any]:
        fact = item["fact"]
        if not _fact_currency_ok(fact):
            return {
                "status": "currency_unknown",
                "reason": f"披露数值币种未知或与模型币种不一致（模型={sheet_ccy_u or '未知'}，披露={fact.get('currency') or '未知'}），不写入",
            }
        raw_val = float(fact["value"])
        raw_sc = float(fact["unit_scale"])
        base_val = raw_val * raw_sc
        write_val = _convert_base_to_model_value(
            base_val,
            value_kind=vkind,
            row_scale=row_scale,
            sign=sign,
            pct_storage=pct_storage,
        )
        return {
            "status": "ok",
            "derived": False,
            "write_value": write_val,
            "disclosed_value": raw_val,
            "disclosed_unit_scale": raw_sc,
            "disclosed_currency": fact.get("currency"),
            "source_id": str(fact.get("source_id") or ""),
            "src_meta": item["src_meta"],
            "fact": fact,
            "formula_label": None,
            "derived_note": None,
            "used_model_subtrahend": False,
            "snap_idx": int(item["snap_idx"]),
        }

    def _make_prederived_ok(item: dict[str, Any], rec: dict[str, Any] | None) -> dict[str, Any]:
        df = item["fact"]
        raw_val = float(df["value"])
        raw_sc = float(df["unit_scale"])
        base_val = raw_val * raw_sc
        write_val = _convert_base_to_model_value(
            base_val,
            value_kind=vkind,
            row_scale=row_scale,
            sign=sign,
            pct_storage=pct_storage,
        )
        flbl = _derivation_formula_from_method(
            df.get("derivation_method"),
            rec["formula_label"] if rec else None,
        )
        dnote = _build_xbrl_derived_note(
            fact=df,
            src_meta=item["src_meta"],
            formula_label=flbl,
            row_scale=row_scale,
            sign=sign,
            value_kind=vkind,
            pct_storage=pct_storage,
            fye_month=eff_fye,
        )
        return {
            "status": "ok",
            "derived": True,
            "write_value": write_val,
            "disclosed_value": raw_val,
            "disclosed_unit_scale": raw_sc,
            "disclosed_currency": df.get("currency"),
            "source_id": str(df.get("source_id") or ""),
            "src_meta": item["src_meta"],
            "fact": df,
            "formula_label": flbl,
            "derived_note": dnote,
            "used_model_subtrahend": False,
            "snap_idx": int(item["snap_idx"]),
        }

    def _reconcile_candidates(cands: list[dict[str, Any]]) -> dict[str, Any]:
        """Compare ALL obtainable candidates across sources & snapshots before deciding.

        - If all collected values agree within tolerance: return the newest snapshot's value
          (breaking same-snapshot ties by tier priority and mapping source_order).
        - If any two collected values disagree: do NOT write; return ``snapshot_conflict``
          listing every distinct candidate value with its kind, source_id, and snapshot.
        """
        assert cands
        vals = [float(c["res"]["write_value"]) for c in cands]
        v_min = min(vals)
        v_max = max(vals)
        tol = max(1e-4, 1e-5 * max(abs(v_min), abs(v_max)))
        if abs(v_max - v_min) > tol:
            ordered = sorted(
                cands,
                key=lambda c: (int(c["snap_idx"]), int(c["tier_priority"]), int(c["source_order"])),
            )
            seen_desc: set[tuple[float, str, str, str]] = set()
            desc_parts: list[str] = []
            cand_records: list[dict[str, Any]] = []
            for c in ordered:
                v_num = float(c["res"]["write_value"])
                ckind = str(c["cand_kind"])
                sid = str(c.get("source_id") or "-")
                slbl = str(c.get("snap_label") or "-")
                sig = (round(v_num, 6), ckind, sid, slbl)
                if sig in seen_desc:
                    continue
                seen_desc.add(sig)
                desc_parts.append(f"{v_num:g}（{ckind}，来源={sid}，快照={slbl}）")
                cand_records.append(
                    {
                        "value": v_num,
                        "kind": ckind,
                        "source_id": sid,
                        "snapshot": slbl,
                        "snap_idx": int(c["snap_idx"]),
                    }
                )
            return {
                "status": "snapshot_conflict",
                "candidates": cand_records,
                "reason": "同期间多来源/多快照取值不一致，列入待定：" + " vs ".join(desc_parts),
            }
        # All collected candidates agree within tolerance -> prefer newest snapshot,
        # then highest-priority tier (XBRL direct > XBRL pre-derived > XBRL diff > table), then source_order.
        best = max(
            cands,
            key=lambda c: (int(c["snap_idx"]), -int(c["tier_priority"]), -int(c["source_order"])),
        )
        return best["res"]

    def _check_ccy_issue_target() -> dict[str, Any] | None:
        ccy_hits = [it for it in mismatched_ccy if _matches_target(it, allow_derived=not is_direct_only)]
        if ccy_hits:
            best_mm = _pick_best_fact_item(ccy_hits)
            assert best_mm is not None
            d_ccy = best_mm["fact"].get("currency")
            return {
                "status": "currency_mismatch",
                "model_currency": sheet_currency,
                "disclosed_currency": d_ccy,
                "disclosed_value": best_mm["fact"].get("value"),
                "disclosed_unit_scale": best_mm["fact"].get("unit_scale"),
                "source_id": str(best_mm["fact"].get("source_id") or ""),
                "reason": f"币种不同（模型为 {sheet_currency}，披露为 {d_ccy}），不写入",
            }
        unk_hits = [it for it in unknown_ccy if _matches_target(it, allow_derived=not is_direct_only)]
        if not unk_hits and not is_instant and not is_direct_only:
            rec_tmp = _derivation_recipe(target_col, eff_fye)
            if rec_tmp is not None:
                unk_hits = [
                    it
                    for it in unknown_ccy
                    if _matches_span(it, rec_tmp["min_start"], rec_tmp["min_end"], rec_tmp["min_span"])
                ]
        if unk_hits:
            best_u = _pick_best_fact_item(unk_hits)
            assert best_u is not None
            return {
                "status": "currency_unknown",
                "model_currency": sheet_currency,
                "disclosed_currency": None,
                "disclosed_value": best_u["fact"].get("value"),
                "disclosed_unit_scale": best_u["fact"].get("unit_scale"),
                "source_id": str(best_u["fact"].get("source_id") or ""),
                "reason": f"披露数值缺少币种（currency 为空，模型为 {sheet_currency or '未知'}），无法确认币种一致，不写入",
            }
        return None

    # 1. Ending balance (instant): collect all direct facts across all sources & snapshots, then compare
    if is_instant:
        inst_cands: list[dict[str, Any]] = []
        for it in matched:
            if _matches_target(it, allow_derived=False) and _fact_currency_ok(it["fact"]):
                res_obj = _make_direct_ok(it)
                if res_obj.get("status") == "ok":
                    inst_cands.append(
                        {
                            "res": res_obj,
                            "snap_idx": int(it["snap_idx"]),
                            "tier_priority": 0 if it["source_kind"] == "xbrl" else 3,
                            "source_order": int(it["source_order"]),
                            "cand_kind": "直接披露",
                            "source_id": res_obj["source_id"],
                            "snap_label": _item_snap_label(it),
                        }
                    )
        if inst_cands:
            return _reconcile_candidates(inst_cands)
        mm = _check_ccy_issue_target()
        if mm is not None:
            return mm
        return {"status": "missing", "reason": f"快照中缺少期末时点数（{t_end.isoformat()}）"}

    recipe = _derivation_recipe(target_col, eff_fye)

    def _build_diff_candidate(
        min_it: dict[str, Any],
        sub_it: dict[str, Any],
    ) -> dict[str, Any] | None:
        assert recipe is not None
        min_f, sub_f = min_it["fact"], sub_it["fact"]
        if not (_fact_currency_ok(min_f) and _fact_currency_ok(sub_f)):
            return None
        if vkind in ("money", "per_share") and min_f.get("currency") != sub_f.get("currency"):
            return None
        min_base = float(min_f["value"]) * float(min_f["unit_scale"])
        sub_base = float(sub_f["value"]) * float(sub_f["unit_scale"])
        diff_base = min_base - sub_base
        write_val = _convert_base_to_model_value(
            diff_base,
            value_kind=vkind,
            row_scale=row_scale,
            sign=sign,
            pct_storage=pct_storage,
        )
        min_disp = _convert_base_to_model_value(
            min_base, value_kind=vkind, row_scale=row_scale, sign=sign, pct_storage=pct_storage
        )
        sub_disp = _convert_base_to_model_value(
            sub_base, value_kind=vkind, row_scale=row_scale, sign=sign, pct_storage=pct_storage
        )
        p_min = _fmt_period_short(recipe["min_span"], recipe["min_end"], eff_fye)
        p_sub = _fmt_period_short(recipe["sub_span"], recipe["sub_end"], eff_fye)
        t_min = _fmt_source_tag(min_it["src_meta"])
        t_sub = _fmt_source_tag(sub_it["src_meta"])
        flbl = recipe["formula_label"]
        dnote = f"< 披露衍生值 {flbl}：{p_min} {_fmt_cite_num(min_disp)}（{t_min}）− {p_sub} {_fmt_cite_num(sub_disp)}（{t_sub}）"
        min_sidx = int(min_it["snap_idx"])
        sub_sidx = int(sub_it["snap_idx"])
        diff_snap_idx = max(min_sidx, sub_sidx)
        min_snap_lbl = _item_snap_label(min_it)
        sub_snap_lbl = _item_snap_label(sub_it)
        snap_lbl = min_snap_lbl if min_snap_lbl == sub_snap_lbl else f"{min_snap_lbl}−{sub_snap_lbl}"
        min_sid = str(min_f.get("source_id") or "")
        sub_sid = str(sub_f.get("source_id") or "")
        pair_sid = min_sid if min_sid == sub_sid or not sub_sid else f"{min_sid}−{sub_sid}"
        same_src = int(min_it["source_order"]) == int(sub_it["source_order"])
        if same_src and min_it["source_kind"] == "xbrl":
            tier_p = 2
        elif same_src:
            tier_p = 5
        else:
            tier_p = 6
        res_obj = {
            "status": "ok",
            "derived": True,
            "write_value": write_val,
            "disclosed_value": round(diff_base / float(min_f["unit_scale"]), 6),
            "disclosed_unit_scale": float(min_f["unit_scale"]),
            "disclosed_currency": min_f.get("currency"),
            "source_id": min_sid,
            "src_meta": min_it["src_meta"],
            "fact": min_f,
            "formula_label": flbl,
            "derived_note": dnote,
            "used_model_subtrahend": False,
            "snap_idx": diff_snap_idx,
        }
        return {
            "res": res_obj,
            "snap_idx": diff_snap_idx,
            "tier_priority": tier_p,
            "source_order": int(min_it["source_order"]),
            "cand_kind": "累计差分",
            "source_id": pair_sid,
            "snap_label": snap_lbl,
        }

    # Helper to collect ALL pairable snapshot cumulative diff candidates across ALL sources & ALL snapshots
    def _collect_snapshot_diffs(items_pool: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if recipe is None:
            return []
        mins = [
            it
            for it in items_pool
            if _matches_span(it, recipe["min_start"], recipe["min_end"], recipe["min_span"])
            and _fact_currency_ok(it["fact"])
        ]
        subs = [
            it
            for it in items_pool
            if _matches_span(it, recipe["sub_start"], recipe["sub_end"], recipe["sub_span"])
            and _fact_currency_ok(it["fact"])
        ]
        if not mins or not subs:
            return []
        out: list[dict[str, Any]] = []
        emitted_pairs: set[tuple[int, int, str, float, str, float, int, int]] = set()
        for min_it in mins:
            for sub_it in subs:
                pair_k = (
                    int(min_it["snap_idx"]),
                    int(sub_it["snap_idx"]),
                    str(min_it["fact"].get("source_id") or ""),
                    float(min_it["fact"]["value"]),
                    str(sub_it["fact"].get("source_id") or ""),
                    float(sub_it["fact"]["value"]),
                    int(min_it["source_order"]),
                    int(sub_it["source_order"]),
                )
                if pair_k in emitted_pairs:
                    continue
                emitted_pairs.add(pair_k)
                dc = _build_diff_candidate(min_it, sub_it)
                if dc is not None:
                    out.append(dc)
        return out

    _NON_ACTUAL_SUBCATS = frozenset({"hist_estimate", "driver_input", "guidance_input", "consensus_snapshot"})

    # Helper to collect ALL model-actuals fallback subtraction candidates (§5) across all minuends:
    # - Subtrahends MUST be verified actual-column constants (category == "input", not in _NON_ACTUAL_SUBCATS)
    #   and NOT listed in ``pending_cells``.
    # - Formula cells (whether cached or uncached) are NEVER accepted as diff subtrahends (deliberately strict,
    #   because manually rolled-over legacy models can leave forecast formulas inside actual columns).
    def _collect_model_subtrahend_diffs(
        items_pool: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        if recipe is None or not model_row_actuals:
            return [], None
        mins = [
            it
            for it in items_pool
            if _matches_span(it, recipe["min_start"], recipe["min_end"], recipe["min_span"])
            and _fact_currency_ok(it["fact"])
        ]
        if not mins:
            return [], None
        prior_vals: list[tuple[str, float]] = []
        want_span = "6M" if target_col["duration_span"] == "6M" else "3M"
        for pq_end in recipe["prior_quarter_ends"]:
            found_av: dict[str, Any] | None = None
            for av in model_row_actuals:
                if av.get("ptype") == "duration" and av.get("span") == want_span:
                    av_end = av.get("end_date")
                    if isinstance(av_end, date) and abs((av_end - pq_end).days) <= 6:
                        found_av = av
                        break
            if found_av is None:
                return [], None
            av_cell = str(found_av.get("cell") or "").strip().upper()
            if row_sheet and av_cell and (row_sheet, av_cell) in pending_key_set:
                return [], {
                    "status": "uncertain_subtrahend",
                    "reason": (
                        f"差分减数格 {found_av.get('cell')}（{found_av.get('period_raw')}）位于上轮待定格清单"
                        f" pending_cells 中（原预测值保留），不得作为实际减数，列入待定"
                    ),
                }
            av_cat = found_av.get("category")
            av_sub = found_av.get("subcategory")
            if av_cat == "formula":
                return [], {
                    "status": "uncertain_subtrahend",
                    "reason": (
                        f"差分减数格 {found_av.get('cell')}（{found_av.get('period_raw')}）为公式"
                        f"（{found_av.get('formula') or '='}），无论有无缓存均不作差分减数，列入待定"
                    ),
                }
            if av_cat != "input" or (av_sub in _NON_ACTUAL_SUBCATS):
                return [], {
                    "status": "uncertain_subtrahend",
                    "reason": (
                        f"差分减数格 {found_av.get('cell')}（{found_av.get('period_raw')}）不是已确认实际常量"
                        f"（category={av_cat}, subcategory={av_sub}），列入待定"
                    ),
                }
            prior_vals.append((str(found_av.get("period_raw") or pq_end.isoformat()), float(found_av["value"])))

        sub_model = sum(v for _, v in prior_vals)
        p_min = _fmt_period_short(recipe["min_span"], recipe["min_end"], eff_fye)
        p_sub = _fmt_period_short(recipe["sub_span"], recipe["sub_end"], eff_fye)
        prior_lbls = "+".join(pl for pl, _ in prior_vals)
        flbl = recipe["formula_label"]

        out: list[dict[str, Any]] = []
        emitted_mins: set[tuple[int, str, float, int]] = set()
        for min_it in mins:
            min_f = min_it["fact"]
            mk = (
                int(min_it["snap_idx"]),
                str(min_f.get("source_id") or ""),
                float(min_f["value"]),
                int(min_it["source_order"]),
            )
            if mk in emitted_mins:
                continue
            emitted_mins.add(mk)
            min_base = float(min_f["value"]) * float(min_f["unit_scale"])
            min_model = _convert_base_to_model_value(
                min_base, value_kind=vkind, row_scale=row_scale, sign=sign, pct_storage=pct_storage
            )
            write_val = round(min_model - sub_model, 6)
            if write_val == 0.0:
                write_val = 0.0
            t_min = _fmt_source_tag(min_it["src_meta"])
            dnote = (
                f"< 披露衍生值 {flbl}：{p_min} {_fmt_cite_num(min_model)}（{t_min}）− "
                f"{p_sub} {_fmt_cite_num(sub_model)}（减数取自模型已有实际值：{prior_lbls}）"
            )
            res_obj = {
                "status": "ok",
                "derived": True,
                "write_value": write_val,
                "disclosed_value": float(min_f["value"]),
                "disclosed_unit_scale": float(min_f["unit_scale"]),
                "disclosed_currency": min_f.get("currency"),
                "source_id": str(min_f.get("source_id") or ""),
                "src_meta": min_it["src_meta"],
                "fact": min_f,
                "formula_label": flbl,
                "derived_note": dnote,
                "used_model_subtrahend": True,
                "snap_idx": int(min_it["snap_idx"]),
            }
            out.append(
                {
                    "res": res_obj,
                    "snap_idx": int(min_it["snap_idx"]),
                    "tier_priority": 7,
                    "source_order": int(min_it["source_order"]),
                    "cand_kind": "模型减数差分",
                    "source_id": res_obj["source_id"],
                    "snap_label": _item_snap_label(min_it),
                }
            )
        return out, None

    # 2. Direct-only rows (EPS, weighted-avg shares, ratios, averages, dedup KPIs) per §5:
    #    collect ALL direct facts across all sources & snapshots, then compare before returning.
    if is_direct_only:
        direct_cands: list[dict[str, Any]] = []
        for it in matched:
            if _matches_target(it, allow_derived=False) and _fact_currency_ok(it["fact"]):
                res_obj = _make_direct_ok(it)
                if res_obj.get("status") == "ok":
                    direct_cands.append(
                        {
                            "res": res_obj,
                            "snap_idx": int(it["snap_idx"]),
                            "tier_priority": 0 if it["source_kind"] == "xbrl" else 3,
                            "source_order": int(it["source_order"]),
                            "cand_kind": "直接披露",
                            "source_id": res_obj["source_id"],
                            "snap_label": _item_snap_label(it),
                        }
                    )
        if direct_cands:
            return _reconcile_candidates(direct_cands)
        mm = _check_ccy_issue_target()
        if mm is not None:
            return mm
        # Compute reference value (from XBRL derived=True or cumulative diff) without writing
        ref_val: float | None = None
        ref_formula: str | None = None
        derived_hits = [it for it in matched if it["fact"].get("derived") and _matches_target(it, allow_derived=True)]
        best_der = _pick_best_fact_item(derived_hits)
        if best_der is not None:
            df = best_der["fact"]
            ref_val = _convert_base_to_model_value(
                float(df["value"]) * float(df["unit_scale"]),
                value_kind=vkind,
                row_scale=row_scale,
                sign=sign,
                pct_storage=pct_storage,
            )
            ref_formula = _derivation_formula_from_method(
                df.get("derivation_method"),
                recipe["formula_label"] if recipe else None,
            )
        else:
            snap_diffs = _collect_snapshot_diffs(matched)
            model_diffs_ref, _ = _collect_model_subtrahend_diffs(matched)
            all_ref_diffs = snap_diffs or model_diffs_ref
            diff_ref = (
                max(all_ref_diffs, key=lambda c: (int(c["snap_idx"]), -int(c["tier_priority"]), -int(c["source_order"])))["res"]
                if all_ref_diffs
                else None
            )
            if diff_ref is not None and diff_ref.get("status") == "ok":
                ref_val = diff_ref["write_value"]
                ref_formula = diff_ref["formula_label"]
        return {
            "status": "pending_direct_only",
            "reference_value": ref_val,
            "reference_formula": ref_formula,
            "reason": (
                f"非流量行（{row_type}/{vkind}）无直接披露单期值，交回手工"
                + (f"（差分参考数 {ref_val:g}，{ref_formula}）" if ref_val is not None else "")
            ),
        }

    # 3. Flow rows: collect ALL obtainable snapshot-based values across ALL sources and ALL snapshots
    #    (direct disclosed + pre-derived + snapshot cumulative diffs) BEFORE deciding; never early-return.
    flow_cands: list[dict[str, Any]] = []

    for it in matched:
        if not _fact_currency_ok(it["fact"]):
            continue
        is_xbrl = it["source_kind"] == "xbrl"
        if not it["fact"].get("derived") and _matches_target(it, allow_derived=False):
            res_obj = _make_direct_ok(it)
            if res_obj.get("status") == "ok":
                flow_cands.append(
                    {
                        "res": res_obj,
                        "snap_idx": int(it["snap_idx"]),
                        "tier_priority": 0 if is_xbrl else 3,
                        "source_order": int(it["source_order"]),
                        "cand_kind": "直接披露",
                        "source_id": res_obj["source_id"],
                        "snap_label": _item_snap_label(it),
                    }
                )
        elif it["fact"].get("derived") and _matches_target(it, allow_derived=True):
            res_obj = _make_prederived_ok(it, recipe)
            flow_cands.append(
                {
                    "res": res_obj,
                    "snap_idx": int(it["snap_idx"]),
                    "tier_priority": 1 if is_xbrl else 4,
                    "source_order": int(it["source_order"]),
                    "cand_kind": "预先衍生",
                    "source_id": res_obj["source_id"],
                    "snap_label": _item_snap_label(it),
                }
            )

    flow_cands.extend(_collect_snapshot_diffs(matched))
    model_diff_cands, model_diff_err = _collect_model_subtrahend_diffs(matched)
    flow_cands.extend(model_diff_cands)

    if flow_cands:
        return _reconcile_candidates(flow_cands)

    if model_diff_err is not None:
        return model_diff_err

    mm = _check_ccy_issue_target()
    if mm is not None:
        return mm
    return {"status": "missing", "reason": f"快照中缺少目标期间数据（{t_start.isoformat()}..{t_end.isoformat()}）"}


def _try_strip_forecast_header(
    sh_data: dict[str, Any],
    col_info: dict[str, Any],
) -> tuple[str | None, str | None]:
    """Return ``(stripped_header_or_none, notice_or_none)`` for a forecast column (§6.2)."""
    if not col_info.get("is_forecast"):
        return None, None
    p_axis = sh_data.get("period_axis") or {}
    header_row = int(p_axis.get("header_row") or 1)
    coord = f"{col_info['col']}{header_row}"
    cells = sh_data.get("cells") or {}
    hcell = cells.get(coord)
    if isinstance(hcell, dict):
        if hcell.get("category") == "formula":
            return (
                None,
                f"列 {col_info['col']} 表头（{coord}）为公式（{hcell.get('formula')}），不是带预测后缀的文字，未修改表头，该列列入待定",
            )
        raw_val = hcell.get("cached_value")
        if not isinstance(raw_val, str):
            return (
                None,
                f"列 {col_info['col']} 表头（{coord}）不是带预测后缀的文字（值={raw_val!r}），未修改表头，该列列入待定",
            )
    else:
        raw_val = col_info.get("raw")
        if not isinstance(raw_val, str):
            return (
                None,
                f"列 {col_info['col']} 表头不是带预测后缀的文字，未修改表头，该列列入待定",
            )

    raw_s = raw_val.strip()
    m = re.match(r"^(.+?)\s*([EeFfPp])$", raw_s)
    if not m:
        return (
            None,
            f"列 {col_info['col']} 表头 '{raw_s}' 不含可去除的预测后缀（E/F/P），未修改表头，该列列入待定",
        )
    stripped = m.group(1).strip()
    if not stripped:
        return (
            None,
            f"列 {col_info['col']} 表头 '{raw_s}' 去除后缀后为空，未修改表头，该列列入待定",
        )
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import model_fingerprint  # lazy local import

    parsed = model_fingerprint.parse_period_header(stripped)
    if parsed is not None and not parsed.get("is_forecast") and parsed.get("kind") == col_info.get("kind"):
        return stripped, None

    # Annual 2-digit headers (e.g. "26E" / "'26E") strip to "26", which model_edit/parse_period_header
    # rejects without "FY". Emit editor-recognized annual form ("FY26" / "FY2026") instead.
    if col_info.get("kind") == "annual":
        m_2yr = re.fullmatch(r"'?(\d{2})", stripped)
        cand_headers: list[str] = []
        if m_2yr:
            cand_headers.append(f"FY{m_2yr.group(1)}")
        norm_hdr = str(col_info.get("normalized") or "").strip()
        if norm_hdr and norm_hdr not in cand_headers:
            cand_headers.append(norm_hdr)
        orig_end = col_info.get("end_date")
        orig_yr = orig_end.year if isinstance(orig_end, date) else None
        for cand_hdr in cand_headers:
            p_cand = model_fingerprint.parse_period_header(cand_hdr)
            if (
                p_cand is not None
                and not p_cand.get("is_forecast")
                and p_cand.get("kind") == "annual"
                and (orig_yr is None or abs(int(p_cand["year"]) - int(orig_yr)) <= 1)
            ):
                return cand_hdr, None

    return (
        None,
        f"列 {col_info['col']} 表头 '{raw_s}' 去除后缀后 '{stripped}' 无法识别为同类型实际期间，未修改表头，该列列入待定",
    )


def _select_prev_actual_col(
    all_cols: list[dict[str, Any]],
    target_col: dict[str, Any],
) -> str | None:
    """Pick the closest preceding actual column (same kind preferred) for ``style_from`` (§6.2)."""
    t_idx = int(target_col["col_index"])
    t_kind = target_col["kind"]
    actuals = [c for c in all_cols if not c["is_forecast"] and c["col"] != target_col["col"]]
    if not actuals:
        return None
    same_before = [c for c in actuals if c["kind"] == t_kind and int(c["col_index"]) < t_idx]
    if same_before:
        return max(same_before, key=lambda c: int(c["col_index"]))["col"]
    any_before = [c for c in actuals if int(c["col_index"]) < t_idx]
    if any_before:
        return max(any_before, key=lambda c: int(c["col_index"]))["col"]
    same_any = [c for c in actuals if c["kind"] == t_kind]
    if same_any:
        return min(same_any, key=lambda c: abs(int(c["col_index"]) - t_idx))["col"]
    return min(actuals, key=lambda c: abs(int(c["col_index"]) - t_idx))["col"]


def _resolve_sheet_columns_checked(
    *,
    sname: str,
    sh_data: dict[str, Any],
    eff_fye: int,
    fye_explicit_or_declared: bool,
    sheet_rows_mapping: list[dict[str, Any]],
    sheet_currency: str | None,
    sheet_scale: int | float | None,
    doc_percent_storage: str,
    indexed_snapshots: list[dict[str, Any]],
    warnings: list[str],
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """Resolve sheet period columns, verifying non-Dec FYE via historical values when header omits FYE (§6.1 #1)."""
    cols = _extract_sheet_columns(sh_data, eff_fye, sheet_name=sname, warnings=warnings)
    if eff_fye == 12 or fye_explicit_or_declared:
        return cols, True, None

    # Non-December FYE and header did not explicitly declare FYE: verify via historical actual values
    actual_cols = [c for c in cols if not c["is_forecast"]]
    if not actual_cols or not sheet_rows_mapping or not indexed_snapshots:
        return (
            cols,
            False,
            f"工作表 {sname}：表头未标明财年截止月（披露为 {eff_fye} 月），且缺少可比历史数据验证列与日期对应关系，整表交回手工",
        )

    mrows = _extract_model_rows(sname, sh_data, actual_cols, doc_percent_storage)
    mrow_by_key = {mr["row_key"]: mr for mr in mrows}

    def _score_fye(cand_fye: int) -> int:
        cand_cols = _extract_sheet_columns(sh_data, cand_fye)
        cand_actual = [c for c in cand_cols if not c["is_forecast"]]
        cand_mrows = _extract_model_rows(sname, sh_data, cand_actual, doc_percent_storage)
        cm_by_key = {mr["row_key"]: mr for mr in cand_mrows}
        hits = 0
        for r in sheet_rows_mapping:
            if r.get("status") != "confirmed" or not r.get("sources"):
                continue
            mr = cm_by_key.get(r["row_key"])
            if mr is None or not mr["actual_values"]:
                continue
            row_scale, sign, pct_st, cerr = _compute_row_conversion_params(
                row_rec=r, sheet_scale=sheet_scale, doc_percent_storage=doc_percent_storage
            )
            if cerr is not None or row_scale is None:
                continue
            mfacts, _, _ = _collect_facts_for_row_sources_detailed(
                r["sources"], indexed_snapshots, sheet_currency, require_known_currency=False
            )
            for av in mr["actual_values"]:
                for it in mfacts:
                    fp = it["fact"].get("period")
                    if isinstance(fp, dict) and _period_matches(
                        av["ptype"], av["start_date"], av["end_date"], av["span"], fp
                    ):
                        exp_v = _convert_base_to_model_value(
                            float(it["fact"]["value"]) * float(it["fact"]["unit_scale"]),
                            value_kind=str(r.get("value_kind") or "money"),
                            row_scale=row_scale,
                            sign=sign,
                            pct_storage=pct_st,
                        )
                        tol = max(abs(exp_v) * 0.005, 1.0 if r.get("value_kind") == "money" else 0.01)
                        if abs(float(av["value"]) - exp_v) <= tol:
                            hits += 1
                            break
        return hits

    fiscal_hits = _score_fye(eff_fye)
    cal_hits = _score_fye(12)
    if fiscal_hits >= 2 and fiscal_hits > cal_hits:
        return cols, True, None
    if cal_hits >= 2 and cal_hits > fiscal_hits and all(
        not bool((sh_data.get("period_axis", {}).get("columns", {}).get(c["col"]) or {}).get("is_fiscal_labeled"))
        for c in cols
    ):
        return _extract_sheet_columns(sh_data, 12, sheet_name=sname, warnings=warnings), True, None

    # Also allow confirmation if existing confirmed rows have >=1 match uniquely on fiscal_fye and 0 on calendar
    if fiscal_hits >= 1 and cal_hits == 0 and any(mrow_by_key.get(r["row_key"]) for r in sheet_rows_mapping):
        return cols, True, None

    return (
        cols,
        False,
        f"工作表 {sname}：表头未标明财年截止月（披露为 {eff_fye} 月），历史数值比对无法唯一确认列与日期对应（财年命中={fiscal_hits}, 自然年命中={cal_hits}），交回手工",
    )


def _match_target_columns(
    cols: list[dict[str, Any]],
    period_specs: list[dict[str, Any]],
    *,
    fye_month: int = 12,
) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], list[dict[str, Any]]]:
    """Match requested ``period_specs`` to sheet columns by date (±6d) and span.

    Returns ``(matched_pairs, ambiguous_items)``. When a bare quarter on a non-December
    FYE company matches distinct columns under fiscal vs calendar interpretations, it is
    reported in ``ambiguous_items`` instead of guessing.
    """
    matched: list[tuple[dict[str, Any], dict[str, Any]]] = []
    ambiguous: list[dict[str, Any]] = []
    seen_cols: set[str] = set()
    for pspec in period_specs:
        primary_cols: dict[str, dict[str, Any]] = {}
        for col in cols:
            if col["duration_span"] == pspec["span"] and abs((col["end_date"] - pspec["end_date"]).days) <= 6:
                if abs((col["start_date"] - pspec["start_date"]).days) <= 6:
                    primary_cols[col["col"]] = col

        alt_cols: dict[str, dict[str, Any]] = {}
        if pspec.get("alt_range") is not None:
            alt_s, alt_e, alt_span = pspec["alt_range"]
            for col in cols:
                if col["duration_span"] == alt_span and abs((col["end_date"] - alt_e).days) <= 6:
                    if abs((col["start_date"] - alt_s).days) <= 6:
                        alt_cols[col["col"]] = col

        if primary_cols and alt_cols and set(primary_cols.keys()) != set(alt_cols.keys()):
            p_desc = ", ".join(f"{c}({col['raw']})" for c, col in primary_cols.items())
            a_desc = ", ".join(f"{c}({col['raw']})" for c, col in alt_cols.items())
            ambiguous.append(
                {
                    "period": str(pspec.get("raw") or pspec["canonical"]),
                    "reason": (
                        f"无前缀期间 '{pspec.get('raw')}' 在财年截止月 {fye_month} 月下同时匹配财年口径列 {p_desc} "
                        f"与自然季口径列 {a_desc}，存在歧义不猜测，整列列入待定"
                    ),
                }
            )
            continue

        chosen_map = primary_cols or alt_cols
        if len(chosen_map) > 1:
            c_desc = ", ".join(f"{c}({col['raw']})" for c, col in chosen_map.items())
            ambiguous.append(
                {
                    "period": str(pspec.get("raw") or pspec["canonical"]),
                    "reason": f"期间 '{pspec.get('raw')}' 同时匹配多列（{c_desc}），存在歧义不猜测，整列列入待定",
                }
            )
            continue
        if len(chosen_map) == 1:
            hit_col = next(iter(chosen_map.values()))
            if hit_col["col"] not in seen_cols:
                seen_cols.add(hit_col["col"])
                eff_pspec = dict(pspec)
                eff_pspec["canonical"] = _date_to_fiscal_period(hit_col["end_date"], hit_col["kind"], fye_month)
                matched.append((eff_pspec, hit_col))
    return matched, ambiguous


def _load_mapping_file_for_autofill(
    workspace_dir: Path,
    ticker: str,
    mapping_path: Path | None,
) -> tuple[dict[str, Any] | None, Path | None, str | None]:
    """Load ``mapping.json`` (default ``data/actuals/<TICKER>/mapping.json``)."""
    mpath = mapping_path or default_mapping_path(workspace_dir, ticker)
    if not mpath.is_file():
        return None, mpath, f"未找到映射文件 {_rel_workspace_path(mpath, workspace_dir)}"
    try:
        doc = _load_json_file(mpath)
    except Exception as exc:
        return None, mpath, f"读取映射文件失败（{exc}）"
    if not isinstance(doc, dict) or not isinstance(doc.get("rows"), list):
        return None, mpath, "映射文件结构无效（缺少 rows 列表）"
    return doc, mpath, None


def _render_fill_report(
    *,
    ticker: str,
    periods_labels: list[str],
    filled_items: list[dict[str, Any]],
    skipped_same_items: list[dict[str, Any]],
    conflict_existing_items: list[dict[str, Any]],
    currency_mismatch_items: list[dict[str, Any]],
    direct_only_pending_items: list[dict[str, Any]],
    other_pending_items: list[dict[str, Any]],
    unconfirmed_mapping_rows: list[dict[str, Any]],
    stale_mapping_rows: list[dict[str, Any]],
    header_notices: list[str],
    sheet_basis_summary: dict[str, dict[str, Any]],
    warnings: list[str],
    skipped_reason: str | None = None,
) -> str:
    """Render Markdown fill report per §8."""
    derived_cnt = sum(1 for it in filled_items if it.get("derived"))
    pending_total = (
        len(unconfirmed_mapping_rows)
        + len(stale_mapping_rows)
        + len(currency_mismatch_items)
        + len(conflict_existing_items)
        + len(direct_only_pending_items)
        + len(other_pending_items)
    )
    per_str = ", ".join(periods_labels) if periods_labels else "-"

    lines: list[str] = [f"# Actuals Autofill Report ({ticker})", ""]
    if skipped_reason:
        lines.extend(
            [
                "## 结论",
                f"- 本轮未使用自动填充：{skipped_reason}（按手工路径继续）。",
                "",
            ]
        )
    else:
        lines.extend(
            [
                "## 结论",
                f"- 期间：{per_str}；计划写入 **{len(filled_items)}** 格（其中 **{derived_cnt}** 格为披露衍生差分得出）；"
                f"跳过已有相同值 **{len(skipped_same_items)}** 格；待定/交回手工 **{pending_total}** 项。",
                "",
            ]
        )

    # 2. Basis summary
    lines.append("## 单位声明与证据（model_basis）")
    if sheet_basis_summary:
        for sname, binfo in sheet_basis_summary.items():
            lines.append(
                f"- **{sname}**：currency={binfo.get('currency') or '-'}, "
                f"unit_scale={binfo.get('unit_scale') or '-'}, "
                f"status={binfo.get('status') or '-'}, "
                f"percent_storage={binfo.get('percent_storage') or 'fraction'}, "
                f"fiscal_year_end_month={binfo.get('fiscal_year_end_month') or 12}"
                + (f" — {binfo['detail']}" if binfo.get("detail") else "")
            )
    else:
        lines.append("（无）")
    lines.append("")

    # 3. Filled cells table
    lines.append(f"## 写入明细（{len(filled_items)}）")
    if filled_items:
        lines.append("| 工作表 | 单元格 | 行标签 | 期间 | 写入值 | 披露原值与单位 | 来源 | 是否差分 |")
        lines.append("| --- | --- | --- | --- | ---: | --- | --- | --- |")
        for it in filled_items:
            raw_unit_str = (
                f"{it['disclosed_value']:g} × {it['disclosed_unit_scale']:g}"
                + (f" {it['disclosed_currency']}" if it.get("disclosed_currency") else "")
            )
            der_str = f"是（{it['formula_label']}）" if it.get("derived") else "否"
            lines.append(
                f"| {it['sheet']} | {it['cell']} | {it['label']} | {it['period']} | "
                f"{it['write_value']:g} | {raw_unit_str} | {it['source_tag']} | {der_str} |"
            )
    else:
        lines.append("（无）")
    lines.append("")

    if skipped_same_items:
        lines.append(f"## 跳过（目标格已有相同值，{len(skipped_same_items)}）")
        for it in skipped_same_items:
            lines.append(f"- `{it['sheet']}!{it['cell']}` {it['label']}（{it['period']}）：现有值 {it['existing_value']:g} == 披露值 {it['write_value']:g}")
        lines.append("")

    # 4. Pending list (§8 item 4)
    lines.append(f"## 待定清单（{pending_total}）")

    lines.append(f"### 待确认映射（{len(unconfirmed_mapping_rows)}）")
    if unconfirmed_mapping_rows:
        for r in unconfirmed_mapping_rows:
            cands = r.get("candidates") or []
            c_txt = "；".join(str(c.get("label") or "") for c in cands[:3]) or "无候选"
            lines.append(f"- **[{r.get('status')}]** `{r.get('row_key')}` → {c_txt}")
    else:
        lines.append("（无）")
    lines.append("")

    lines.append(f"### 失效映射（stale，{len(stale_mapping_rows)}）")
    if stale_mapping_rows:
        for r in stale_mapping_rows:
            cands = r.get("candidates") or []
            c_txt = "；".join(str(c.get("label") or "") for c in cands[:3]) or "无新候选"
            lines.append(f"- `{r.get('row_key')}` → 新候选：{c_txt}")
    else:
        lines.append("（无）")
    lines.append("")

    lines.append(f"### 币种不同（{len(currency_mismatch_items)}）")
    if currency_mismatch_items:
        for it in currency_mismatch_items:
            lines.append(
                f"- `{it['sheet']}!{it['cell']}` {it['label']}（{it['period']}）：{it['reason']}"
            )
    else:
        lines.append("（无）")
    lines.append("")

    lines.append(f"### 与模型现有值不同（{len(conflict_existing_items)}）")
    if conflict_existing_items:
        lines.append("| 工作表 | 单元格 | 行标签 | 期间 | 模型现有值 | 披露换算值 | 说明 |")
        lines.append("| --- | --- | --- | --- | ---: | ---: | --- |")
        for it in conflict_existing_items:
            lines.append(
                f"| {it['sheet']} | {it['cell']} | {it['label']} | {it['period']} | "
                f"{it['existing_value']} | {it['write_value']:g} | 不覆盖，请人工核对 |"
            )
    else:
        lines.append("（无）")
    lines.append("")

    lines.append(f"### 非流量行无直接披露（附参考数，{len(direct_only_pending_items)}）")
    if direct_only_pending_items:
        for it in direct_only_pending_items:
            ref_part = (
                f"；参考数（{it['reference_formula'] or '差分'}）：{it['reference_value']:g}"
                if it.get("reference_value") is not None
                else "；无可用参考数"
            )
            lines.append(
                f"- `{it['sheet']}!{it['cell']}` {it['label']}（{it['period']}）：{it['reason']}{ref_part}"
            )
    else:
        lines.append("（无）")
    lines.append("")

    if other_pending_items:
        lines.append(f"### 其他交回手工项（{len(other_pending_items)}）")
        for it in other_pending_items:
            loc = f"`{it['sheet']}!{it['cell']}` " if it.get("cell") else f"`{it.get('row_key') or it.get('sheet')}` "
            lines.append(f"- {loc}{it.get('label') or ''}（{it.get('period') or '-'}）：{it['reason']}")
        lines.append("")

    if header_notices:
        lines.append(f"## 表头提示（{len(header_notices)}）")
        for hn in header_notices:
            lines.append(f"- {hn}")
        lines.append("")

    if warnings:
        lines.append("## 提示与警告")
        for w in warnings:
            lines.append(f"- {w}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def build_plan(
    *,
    workspace_dir: Path,
    ticker: str,
    fingerprint: dict[str, Any],
    periods_args: list[str] | None = None,
    snapshots_args: list[str] | None = None,
    mapping_path: Path | None = None,
    mode: str = "update",
) -> dict[str, Any]:
    """Generate a ``model_edit.py apply`` edit plan and fill report without touching ``.xlsx`` (§5, §6.1–§6.2)."""
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import model_basis  # lazy local import

    tk = str(ticker or "").strip().upper()
    if not tk:
        raise ValueError("ticker must be non-empty")

    loaded_snapshots, warnings = _load_snapshots(
        workspace_dir=workspace_dir,
        ticker=tk,
        snapshots_args=snapshots_args,
    )
    if not loaded_snapshots:
        reason = "暂无披露快照"
        rep = _render_fill_report(
            ticker=tk,
            periods_labels=[],
            filled_items=[],
            skipped_same_items=[],
            conflict_existing_items=[],
            currency_mismatch_items=[],
            direct_only_pending_items=[],
            other_pending_items=[],
            unconfirmed_mapping_rows=[],
            stale_mapping_rows=[],
            header_notices=[],
            sheet_basis_summary={},
            warnings=warnings,
            skipped_reason=reason,
        )
        return {
            "skipped": True,
            "reason": "no_snapshots",
            "plan": None,
            "report_md": rep,
            "filled_cells": 0,
            "derived_cells": 0,
            "pending_items": 0,
            "skipped_same_value": 0,
            "conflict_existing_value": 0,
            "warnings": warnings,
        }

    mapping_doc, eff_mapping_path, map_err = _load_mapping_file_for_autofill(workspace_dir, tk, mapping_path)
    if mapping_doc is None:
        reason = map_err or "未找到映射文件"
        rep = _render_fill_report(
            ticker=tk,
            periods_labels=[],
            filled_items=[],
            skipped_same_items=[],
            conflict_existing_items=[],
            currency_mismatch_items=[],
            direct_only_pending_items=[],
            other_pending_items=[],
            unconfirmed_mapping_rows=[],
            stale_mapping_rows=[],
            header_notices=[],
            sheet_basis_summary={},
            warnings=warnings,
            skipped_reason=reason,
        )
        return {
            "skipped": True,
            "reason": "no_mapping",
            "plan": None,
            "report_md": rep,
            "filled_cells": 0,
            "derived_cells": 0,
            "pending_items": 0,
            "skipped_same_value": 0,
            "conflict_existing_value": 0,
            "warnings": warnings,
        }

    all_mapping_rows = [r for r in (mapping_doc.get("rows") or []) if isinstance(r, dict)]
    fill_rows = [r for r in all_mapping_rows if str(r.get("role") or "fill") == "fill"]
    confirmed_fill_rows = [r for r in fill_rows if str(r.get("status") or "") == "confirmed"]
    unconfirmed_mapping_rows = [
        r for r in fill_rows if str(r.get("status") or "") in ("proposed", "ambiguous", "unmapped")
    ]
    stale_mapping_rows = [r for r in fill_rows if str(r.get("status") or "") == "stale"]

    if not confirmed_fill_rows:
        reason = "映射中没有 status=confirmed 的可填充行"
        rep = _render_fill_report(
            ticker=tk,
            periods_labels=[],
            filled_items=[],
            skipped_same_items=[],
            conflict_existing_items=[],
            currency_mismatch_items=[],
            direct_only_pending_items=[],
            other_pending_items=[],
            unconfirmed_mapping_rows=unconfirmed_mapping_rows,
            stale_mapping_rows=stale_mapping_rows,
            header_notices=[],
            sheet_basis_summary={},
            warnings=warnings,
            skipped_reason=reason,
        )
        return {
            "skipped": True,
            "reason": "no_confirmed_rows",
            "plan": None,
            "report_md": rep,
            "filled_cells": 0,
            "derived_cells": 0,
            "pending_items": len(unconfirmed_mapping_rows) + len(stale_mapping_rows),
            "skipped_same_value": 0,
            "conflict_existing_value": 0,
            "warnings": warnings,
        }

    indexed_snapshots = _preindex_snapshots(loaded_snapshots)
    snap_fyes = [
        int(s["data"]["fiscal_year_end_month"])
        for s in loaded_snapshots
        if isinstance(s["data"].get("fiscal_year_end_month"), int)
        and 1 <= int(s["data"]["fiscal_year_end_month"]) <= 12
    ]
    snapshot_fye: int | None = snap_fyes[-1] if snap_fyes else None

    mb_doc = mapping_doc.get("model_basis") if isinstance(mapping_doc.get("model_basis"), dict) else {}
    mb_doc_fye = mb_doc.get("fiscal_year_end_month")
    doc_pct_storage = (
        model_basis.normalize_percent_storage(mb_doc.get("percent_storage")) or "fraction"
    )
    default_fye = (
        int(mb_doc_fye)
        if isinstance(mb_doc_fye, int) and not isinstance(mb_doc_fye, bool) and 1 <= mb_doc_fye <= 12
        else (snapshot_fye if snapshot_fye is not None else 12)
    )

    eff_periods_args = list(periods_args or [])
    if not eff_periods_args:
        latest_snap_period = str(loaded_snapshots[-1].get("period") or "").strip()
        if latest_snap_period:
            eff_periods_args = [latest_snap_period]

    existing_pending_cells: set[str] = {
        f"{pk[0]}!{pk[1]}"
        for raw_ref in (mapping_doc.get("pending_cells") or [])
        if isinstance(raw_ref, str)
        for pk in [_normalize_pending_cell_key(raw_ref)]
        if pk is not None
    }
    updated_pending_cells: set[str] = set(existing_pending_cells)

    target_sheets = _select_model_sheets(fingerprint, tk)
    cell_edits: list[dict[str, Any]] = []
    rollover_actual_cols: dict[str, list[str]] = {}
    plan_source_notes: dict[str, str] = {}

    filled_items: list[dict[str, Any]] = []
    skipped_same_items: list[dict[str, Any]] = []
    conflict_existing_items: list[dict[str, Any]] = []
    currency_mismatch_items: list[dict[str, Any]] = []
    direct_only_pending_items: list[dict[str, Any]] = []
    other_pending_items: list[dict[str, Any]] = []
    header_notices: list[str] = []
    sheet_basis_summary: dict[str, dict[str, Any]] = {}
    matched_period_labels: list[str] = []
    latest_period_end: date | None = None

    for sname in target_sheets:
        try:
            sh_data = (fingerprint.get("sheets") or {}).get(sname) or {}
            p_axis = sh_data.get("period_axis") or {}
            cells = sh_data.get("cells") or {}
            header_row = int(p_axis.get("header_row") or 1)
            source_note_col = p_axis.get("source_note_col")
            note_col_letter = (
                _col_index_to_letter(int(source_note_col))
                if isinstance(source_note_col, int) and source_note_col > 0
                else (str(source_note_col).upper() if isinstance(source_note_col, str) and source_note_col.strip() else None)
            )

            resolved = model_basis.resolve_model_basis(workspace_dir, tk, sname, fingerprint)
            mb_sheets = mb_doc.get("sheets") if isinstance(mb_doc.get("sheets"), dict) else {}
            _, map_sheet_basis = model_basis._find_sheet_entry(mb_sheets, sname)

            eff_ccy = resolved.get("currency")
            eff_scale = resolved.get("unit_scale")
            basis_status = resolved.get("status")
            if basis_status == "unknown" and isinstance(map_sheet_basis, dict) and str(map_sheet_basis.get("status") or "").lower() == "confirmed":
                eff_ccy = map_sheet_basis.get("currency")
                eff_scale = map_sheet_basis.get("unit_scale")
                basis_status = "declared"

            hdr_fy_explicit = bool(p_axis.get("fiscal_year_end_explicit")) and p_axis.get("fiscal_year_end_month") is not None
            explicit_decl_fye = _get_explicitly_declared_fye(workspace_dir, tk, sheet=sname)
            decl_fye_present = explicit_decl_fye is not None
            fye_known = bool(decl_fye_present or hdr_fy_explicit or snapshot_fye is not None)
            if decl_fye_present:
                eff_fye = explicit_decl_fye
            elif hdr_fy_explicit:
                eff_fye = int(p_axis["fiscal_year_end_month"])
            elif snapshot_fye is not None:
                eff_fye = snapshot_fye
            else:
                eff_fye = default_fye

            eff_pct_storage = (
                model_basis.normalize_percent_storage(resolved.get("percent_storage")) or doc_pct_storage
            )

            sheet_basis_summary[sname] = {
                "currency": eff_ccy,
                "unit_scale": eff_scale,
                "status": basis_status,
                "percent_storage": eff_pct_storage,
                "fiscal_year_end_month": eff_fye,
                "detail": resolved.get("detail") or "",
            }

            if basis_status == "conflict":
                warnings.append(f"工作表 {sname}：单位声明与表头冲突（{resolved.get('detail')}），跳过该工作表")
                other_pending_items.append(
                    {"sheet": sname, "cell": None, "label": "(整表)", "period": "-", "reason": str(resolved.get("detail") or "单位冲突")}
                )
                continue

            period_specs, p_warns = _expand_period_specs(eff_periods_args, eff_fye)
            warnings.extend(p_warns)

            sheet_confirmed_fill = [r for r in confirmed_fill_rows if str(r.get("sheet") or "") == sname]
            if not sheet_confirmed_fill:
                continue

            cols, cols_ok, col_err = _resolve_sheet_columns_checked(
                sname=sname,
                sh_data=sh_data,
                eff_fye=eff_fye,
                fye_explicit_or_declared=(hdr_fy_explicit or decl_fye_present),
                sheet_rows_mapping=sheet_confirmed_fill,
                sheet_currency=eff_ccy,
                sheet_scale=eff_scale,
                doc_percent_storage=eff_pct_storage,
                indexed_snapshots=indexed_snapshots,
                warnings=warnings,
            )
            if not cols_ok:
                warnings.append(col_err or f"工作表 {sname}：期间列与日期无法确认，交回手工")
                other_pending_items.append(
                    {"sheet": sname, "cell": None, "label": "(整表期间列)", "period": "-", "reason": col_err or "期间列无法确认"}
                )
                continue

            target_pairs, amb_period_items = _match_target_columns(cols, period_specs, fye_month=eff_fye)
            for amb in amb_period_items:
                warnings.append(f"工作表 {sname}：{amb['reason']}")
                other_pending_items.append(
                    {
                        "sheet": sname,
                        "cell": None,
                        "label": f"(期间 {amb['period']})",
                        "period": amb["period"],
                        "reason": amb["reason"],
                    }
                )
            if not target_pairs:
                if not amb_period_items:
                    if not fye_known and any(c.get("is_fiscal_labeled") for c in cols):
                        fl_cols = ", ".join(f"{c['col']}({c['raw']})" for c in cols if c.get("is_fiscal_labeled"))
                        msg = (
                            f"工作表 {sname}：快照、表头与声明均未提供财年截止月，"
                            f"财年写法表头（{fl_cols}）不假定 12 月，相关列列入待定"
                        )
                        warnings.append(msg)
                        other_pending_items.append(
                            {
                                "sheet": sname,
                                "cell": None,
                                "label": "(财年表头列)",
                                "period": ", ".join(p["canonical"] for p in period_specs),
                                "reason": msg,
                            }
                        )
                    else:
                        warnings.append(
                            f"工作表 {sname}：未找到匹配目标期间 {', '.join(p['canonical'] for p in period_specs)} 的列"
                        )
                continue

            import model_fingerprint  # lazy local import for ratio-formula detection

            actual_cols = [c for c in cols if not c["is_forecast"]]
            mrows = _extract_model_rows(sname, sh_data, actual_cols, eff_pct_storage, warnings=warnings)
            mrows_by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for mr in mrows:
                mrows_by_key[mr["row_key"]].append(mr)
            sheet_fill_row_nums: set[int] = {int(mr["row_hint"]) for mr in mrows if mr.get("role") == "fill"}
            for r_fill in fill_rows:
                if str(r_fill.get("sheet") or "") == sname and isinstance(r_fill.get("row_hint"), int):
                    sheet_fill_row_nums.add(int(r_fill["row_hint"]))

            for pspec, tcol in target_pairs:
                tcol_l = tcol["col"]
                per_label = pspec["canonical"]
                if not fye_known and tcol.get("is_fiscal_labeled"):
                    msg = (
                        f"工作表 {sname} 列 {tcol_l}（{tcol['raw']}）：快照、表头与声明均未提供财年截止月，"
                        f"财年写法表头不假定 12 月，该列列入待定"
                    )
                    warnings.append(msg)
                    other_pending_items.append(
                        {
                            "sheet": sname,
                            "cell": f"{tcol_l}{header_row}",
                            "label": f"(整列 {tcol_l} {tcol['raw']})",
                            "period": per_label,
                            "reason": msg,
                        }
                    )
                    continue
                if per_label not in matched_period_labels:
                    matched_period_labels.append(per_label)
                t_end = tcol.get("end_date")
                if isinstance(t_end, date) and (latest_period_end is None or t_end > latest_period_end):
                    latest_period_end = t_end
                prev_act_col = _select_prev_actual_col(cols, tcol)

                # For forecast columns, verify header can be converted to an editor-recognized actual header
                # BEFORE emitting any data edits (otherwise model_edit skips rollover_actual_cells -> C03).
                stripped_hdr: str | None = None
                if tcol["is_forecast"]:
                    stripped_hdr, hdr_notice = _try_strip_forecast_header(sh_data, tcol)
                    if stripped_hdr is None:
                        msg = hdr_notice or f"列 {tcol_l} 表头无法转为实际期间，未修改表头，该列列入待定"
                        header_notices.append(msg)
                        other_pending_items.append(
                            {
                                "sheet": sname,
                                "cell": f"{tcol_l}{header_row}",
                                "label": f"(整列 {tcol_l})",
                                "period": per_label,
                                "reason": msg,
                            }
                        )
                        continue

                col_data_edits: list[dict[str, Any]] = []
                col_sources_used: list[dict[str, Any]] = []
                col_seen_src_ids: set[str] = set()
                col_written_rows: set[int] = set()
                col_same_rows: set[int] = set()

                for r in sheet_confirmed_fill:
                    try:
                        rk = str(r.get("row_key") or "")
                        lbl = str(r.get("label") or "")
                        srcs = r.get("sources") or []
                        if not srcs:
                            other_pending_items.append(
                                {
                                    "sheet": sname,
                                    "cell": None,
                                    "row_key": rk,
                                    "label": lbl,
                                    "period": per_label,
                                    "reason": "已确认行但 sources 为空，已跳过",
                                }
                            )
                            continue

                        fp_hits = mrows_by_key.get(rk) or []
                        mr: dict[str, Any] | None = None
                        if len(fp_hits) == 1:
                            mr = fp_hits[0]
                        elif len(fp_hits) > 1:
                            hint = r.get("row_hint")
                            by_hint = [m for m in fp_hits if m["row_hint"] == hint]
                            if len(by_hint) == 1:
                                mr = by_hint[0]
                            else:
                                other_pending_items.append(
                                    {
                                        "sheet": sname,
                                        "cell": None,
                                        "row_key": rk,
                                        "label": lbl,
                                        "period": per_label,
                                        "reason": f"当前模型中按 row_key 匹配到 {len(fp_hits)} 行，无法唯一定位",
                                    }
                                )
                                continue
                        else:
                            other_pending_items.append(
                                {
                                    "sheet": sname,
                                    "cell": None,
                                    "row_key": rk,
                                    "label": lbl,
                                    "period": per_label,
                                    "reason": "当前模型中未找到该行，交回手工",
                                }
                            )
                            continue

                        row_num = int(mr["row_hint"])
                        coord = f"{tcol_l}{row_num}"

                        val_res = _resolve_value_for_row_period(
                            row_rec=r,
                            target_col=tcol,
                            eff_fye=eff_fye,
                            sheet_currency=eff_ccy,
                            sheet_scale=eff_scale,
                            doc_percent_storage=eff_pct_storage,
                            indexed_snapshots=indexed_snapshots,
                            model_row_actuals=mr.get("actual_values") or [],
                            pending_cells=existing_pending_cells,
                        )
                        vst = val_res["status"]
                        if vst == "currency_mismatch":
                            currency_mismatch_items.append(
                                {
                                    "sheet": sname,
                                    "cell": coord,
                                    "row_key": rk,
                                    "label": lbl,
                                    "period": per_label,
                                    "reason": val_res["reason"],
                                }
                            )
                            continue
                        if vst == "pending_direct_only":
                            direct_only_pending_items.append(
                                {
                                    "sheet": sname,
                                    "cell": coord,
                                    "row_key": rk,
                                    "label": lbl,
                                    "period": per_label,
                                    "reference_value": val_res.get("reference_value"),
                                    "reference_formula": val_res.get("reference_formula"),
                                    "reason": val_res["reason"],
                                }
                            )
                            continue
                        if vst != "ok":
                            other_pending_items.append(
                                {
                                    "sheet": sname,
                                    "cell": coord,
                                    "row_key": rk,
                                    "label": lbl,
                                    "period": per_label,
                                    "reason": val_res.get("reason") or "未获取到披露数值",
                                }
                            )
                            continue

                        write_val = val_res["write_value"]
                        ex_cell = cells.get(coord)

                        # Formula-cell overwrite policy (§6.1 & §6.3):
                        # 1. Rolling-over forecast column (tcol["is_forecast"] == True, header suffix stripped):
                        #    - Detail (role: fill, non-ratio) forecast formulas ARE replaced by disclosed actual values
                        #      per §6.3 (model_edit.py registers them in rollover_actual_cells so C03 auto-exempts).
                        #    - Ratio-row forecast formulas are NOT overwritten (preserved & put in pending, because
                        #      model_edit.py excludes ratio cells from rollover_actual_cells and overwriting trips C03).
                        # 2. Already-actual column (not tcol["is_forecast"]):
                        #    - ANY formula cell (category == "formula", whether cached or uncached) is NEVER overwritten;
                        #      it is treated as an existing value and routed to conflict_existing_items / pending.
                        #      Only empty cells are filled in an already-actual column.
                        if tcol["is_forecast"] and isinstance(ex_cell, dict) and ex_cell.get("category") == "formula":
                            ex_nf = str((ex_cell.get("role_norm") or {}).get("num_fmt") or "")
                            row_nf = str(mr.get("num_fmt") or "")
                            is_ratio_target = (
                                str(r.get("row_type") or "") == "ratio"
                                or str(r.get("value_kind") or "") == "percent"
                                or bool(model_fingerprint._RATIO_FMT_RE.search(ex_nf))
                                or bool(model_fingerprint._RATIO_FMT_RE.search(row_nf))
                                or model_fingerprint.is_ratio_formula(ex_cell.get("formula"))
                            )
                            if is_ratio_target:
                                other_pending_items.append(
                                    {
                                        "sheet": sname,
                                        "cell": coord,
                                        "row_key": rk,
                                        "label": lbl,
                                        "period": per_label,
                                        "reason": (
                                            f"比率行目标格当前为预测公式（{ex_cell.get('formula')}），"
                                            f"保留公式不覆盖（披露值 {write_val:g}），列入待定"
                                        ),
                                    }
                                )
                                continue

                        # Already-actual column (not tcol["is_forecast"]): never overwrite any formula cell
                        # (cached or uncached) or differing constant; skip identical constants.
                        if not tcol["is_forecast"] and isinstance(ex_cell, dict):
                            if ex_cell.get("category") == "formula":
                                f_txt = str(ex_cell.get("formula") or "<formula>")
                                cv = ex_cell.get("cached_value")
                                ex_desc = f"{f_txt} (cached={cv})" if cv is not None else f"{f_txt} (未缓存)"
                                conflict_existing_items.append(
                                    {
                                        "sheet": sname,
                                        "cell": coord,
                                        "row_key": rk,
                                        "label": lbl,
                                        "period": per_label,
                                        "existing_value": ex_desc,
                                        "write_value": write_val,
                                    }
                                )
                                continue
                            if ex_cell.get("cached_value") is not None:
                                ex_num = _normalize_number(ex_cell.get("cached_value"))
                                if ex_num is not None:
                                    tol_eq = max(1e-6, 1e-5 * max(abs(float(ex_num)), abs(float(write_val))))
                                    if abs(float(ex_num) - float(write_val)) <= tol_eq:
                                        col_same_rows.add(row_num)
                                        skipped_same_items.append(
                                            {
                                                "sheet": sname,
                                                "cell": coord,
                                                "row_key": rk,
                                                "label": lbl,
                                                "period": per_label,
                                                "existing_value": float(ex_num),
                                                "write_value": write_val,
                                            }
                                        )
                                        continue
                                    conflict_existing_items.append(
                                        {
                                            "sheet": sname,
                                            "cell": coord,
                                            "row_key": rk,
                                            "label": lbl,
                                            "period": per_label,
                                            "existing_value": float(ex_num),
                                            "write_value": write_val,
                                        }
                                    )
                                    continue
                                else:
                                    conflict_existing_items.append(
                                        {
                                            "sheet": sname,
                                            "cell": coord,
                                            "row_key": rk,
                                            "label": lbl,
                                            "period": per_label,
                                            "existing_value": str(ex_cell.get("cached_value")),
                                            "write_value": write_val,
                                        }
                                    )
                                    continue

                        edit_obj: dict[str, Any] = {
                            "sheet": sname,
                            "cell": coord,
                            "value": write_val,
                        }
                        if prev_act_col:
                            edit_obj["style_from"] = f"{prev_act_col}{row_num}"

                        src_meta = val_res.get("src_meta") or {}
                        src_tag = _fmt_source_tag(src_meta)
                        src_id = val_res.get("source_id") or ""
                        if src_id and src_id not in col_seen_src_ids:
                            col_seen_src_ids.add(src_id)
                            col_sources_used.append(src_meta)

                        if val_res.get("derived") and val_res.get("derived_note"):
                            dnote = str(val_res["derived_note"])
                            # §5: write note to row's note column ONLY if empty or already a source note (`< ...`)
                            existing_note = ""
                            if note_col_letter:
                                ncell = cells.get(f"{note_col_letter}{row_num}")
                                if isinstance(ncell, dict) and ncell.get("cached_value") is not None:
                                    existing_note = str(ncell.get("cached_value") or "").strip()
                            if not existing_note or existing_note.startswith(("<", "＜")):
                                edit_obj["note"] = dnote
                            # Always record full derived citation in plan-level source_notes
                            plan_source_notes[f"{sname}!{coord}"] = dnote.lstrip("<＜ ").strip()
                        else:
                            # Record cell-level note when from a non-primary source (e.g. table when col also uses XBRL)
                            if src_meta.get("kind") == "table":
                                tbl_name = (val_res.get("fact") or {}).get("locator", {}).get("table")
                                path_s = str(src_meta.get("path") or "").strip()
                                cell_cite = f"{src_tag}" + (f", table={tbl_name}" if tbl_name else "") + (f"; {path_s}" if path_s else "")
                                plan_source_notes[f"{sname}!{coord}"] = cell_cite

                        col_data_edits.append(edit_obj)
                        col_written_rows.add(row_num)
                        filled_items.append(
                            {
                                "sheet": sname,
                                "cell": coord,
                                "row_key": rk,
                                "label": lbl,
                                "period": per_label,
                                "write_value": write_val,
                                "disclosed_value": val_res["disclosed_value"],
                                "disclosed_unit_scale": val_res["disclosed_unit_scale"],
                                "disclosed_currency": val_res.get("disclosed_currency"),
                                "source_id": src_id,
                                "source_tag": src_tag,
                                "derived": bool(val_res.get("derived")),
                                "formula_label": val_res.get("formula_label"),
                                "derived_note": val_res.get("derived_note"),
                            }
                        )
                    except Exception as exc:
                        warnings.append(f"row {r.get('row_key')}: skipped due to error ({exc})")
                        other_pending_items.append(
                            {
                                "sheet": sname,
                                "cell": None,
                                "row_key": str(r.get("row_key") or ""),
                                "label": str(r.get("label") or ""),
                                "period": per_label,
                                "reason": f"处理异常：{exc}",
                            }
                        )

                # Maintain pending_cells for rolled-over forecast columns:
                # - Any cell written or confirmed equal is cleared from pending_cells.
                # - Any unwritten fill row in a forecast column that rolls over to actual keeps its
                #   original forecast value/formula and is recorded in pending_cells so future diff
                #   calculations never treat it as a confirmed actual subtrahend.
                for done_rn in col_written_rows | col_same_rows:
                    updated_pending_cells.discard(f"{sname}!{tcol_l.upper()}{done_rn}")

                if col_data_edits:
                    # Header suffix stripping for forecast columns (§6.2, already verified above)
                    if tcol["is_forecast"] and stripped_hdr is not None:
                        hdr_edit: dict[str, Any] = {
                            "sheet": sname,
                            "cell": f"{tcol_l}{header_row}",
                            "value": stripped_hdr,
                        }
                        if prev_act_col:
                            hdr_edit["style_from"] = f"{prev_act_col}{header_row}"
                        cell_edits.append(hdr_edit)

                        for fill_rn in sorted(sheet_fill_row_nums):
                            if fill_rn not in col_written_rows:
                                updated_pending_cells.add(f"{sname}!{tcol_l.upper()}{fill_rn}")

                    cell_edits.extend(col_data_edits)

                    if tcol["is_forecast"] and str(mode or "update").strip().lower() != "backfill":
                        rollover_actual_cols.setdefault(sname, [])
                        if tcol_l not in rollover_actual_cols[sname]:
                            rollover_actual_cols[sname].append(tcol_l)

                    # Column-level source_notes entry (§6.2)
                    col_sources_sorted = sorted(
                        col_sources_used,
                        key=lambda s: (0 if s.get("kind") == "xbrl" else 1, str(s.get("source_id") or "")),
                    )
                    src_bits: list[str] = []
                    for sm in col_sources_sorted:
                        tag = _fmt_source_tag(sm)
                        p_rel = str(sm.get("path") or "").strip()
                        bit = f"{tag} ({p_rel})" if p_rel else tag
                        if bit not in src_bits:
                            src_bits.append(bit)
                    col_note_parts = [
                        f"{per_label}, {tcol['start_date'].isoformat()}..{tcol['end_date'].isoformat()}"
                        + (f", {eff_ccy}" if eff_ccy else ""),
                    ]
                    if src_bits:
                        col_note_parts.append("; ".join(src_bits))
                    plan_source_notes[f"{sname}!{tcol_l}"] = "; ".join(col_note_parts)
        except Exception as exc:
            warnings.append(f"sheet {sname}: skipped due to error ({exc})")

    report_md = _render_fill_report(
        ticker=tk,
        periods_labels=matched_period_labels or eff_periods_args,
        filled_items=filled_items,
        skipped_same_items=skipped_same_items,
        conflict_existing_items=conflict_existing_items,
        currency_mismatch_items=currency_mismatch_items,
        direct_only_pending_items=direct_only_pending_items,
        other_pending_items=other_pending_items,
        unconfirmed_mapping_rows=unconfirmed_mapping_rows,
        stale_mapping_rows=stale_mapping_rows,
        header_notices=header_notices,
        sheet_basis_summary=sheet_basis_summary,
        warnings=warnings,
    )

    derived_cnt = sum(1 for it in filled_items if it.get("derived"))
    pending_cnt = (
        len(unconfirmed_mapping_rows)
        + len(stale_mapping_rows)
        + len(currency_mismatch_items)
        + len(conflict_existing_items)
        + len(direct_only_pending_items)
        + len(other_pending_items)
    )

    sorted_pending_cells = sorted(updated_pending_cells)
    latest_period_end_iso = latest_period_end.isoformat() if latest_period_end is not None else None

    if not cell_edits:
        skip_reason = "all_cells_already_match" if skipped_same_items else "no_cells_to_fill"
        return {
            "skipped": True,
            "reason": skip_reason,
            "plan": None,
            "report_md": report_md,
            "periods": matched_period_labels,
            "period_end": latest_period_end_iso,
            "filled_cells": 0,
            "derived_cells": 0,
            "pending_items": pending_cnt,
            "pending_cells": sorted_pending_cells,
            "skipped_same_value": len(skipped_same_items),
            "conflict_existing_value": len(conflict_existing_items),
            "filled_items": filled_items,
            "warnings": warnings,
        }

    plan_doc: dict[str, Any] = {
        "mode": "update",
        "cell_edits": cell_edits,
    }
    if rollover_actual_cols:
        plan_doc["rollover_actual_cols"] = {sh: cols_l for sh, cols_l in sorted(rollover_actual_cols.items())}
    if plan_source_notes:
        plan_doc["source_notes"] = dict(sorted(plan_source_notes.items()))

    return {
        "skipped": False,
        "reason": None,
        "plan": plan_doc,
        "report_md": report_md,
        "periods": matched_period_labels,
        "period_end": latest_period_end_iso,
        "filled_cells": len(filled_items),
        "derived_cells": derived_cnt,
        "pending_items": pending_cnt,
        "pending_cells": sorted_pending_cells,
        "skipped_same_value": len(skipped_same_items),
        "conflict_existing_value": len(conflict_existing_items),
        "filled_items": filled_items,
        "warnings": warnings,
    }


def reconcile_pending_cells(
    *,
    workspace_dir: Path,
    ticker: str,
    fingerprint: dict[str, Any],
    coord_map: dict[str, Any] | None = None,
    mapping_path: Path | None = None,
) -> dict[str, Any]:
    """Settle ``mapping.json["pending_cells"]`` ONCE against the final saved model.

    1) Shifts existing ``pending_cells`` ONCE through cumulative ``coord_map`` ops,
       removing cells that now hold a confirmed actual numeric constant (and, when
       ``coord_map`` is provided, were touched during the round) while keeping
       formulas, empty cells, untouched forecast constants, or forecast columns.
    2) Inspects rolled-over columns in ``coord_map["rollover_actual_cols"]`` on the
       final model and marks any mapped ``role == "fill"`` row that was not filled
       with a touched actual numeric constant as pending so next quarter's diff
       never uses it as an actual subtrahend.
    """
    tk = str(ticker or "").strip().upper()
    # Fingerprint mapping.json BEFORE parsing it: if a newer run rewrites the
    # file at any point after this, the check right before our write fails and
    # the write is dropped instead of overwriting the newer file.
    _pre_doc, _pre_path, _ = _load_mapping_file_for_autofill(workspace_dir, tk, mapping_path)
    try:
        read_digest = (
            hashlib.sha256(_pre_path.read_bytes()).hexdigest()
            if _pre_path is not None and _pre_path.is_file()
            else None
        )
    except OSError:
        read_digest = None
    mapping_doc, eff_mapping_path, map_err = _load_mapping_file_for_autofill(
        workspace_dir, tk, mapping_path
    )
    if mapping_doc is None or eff_mapping_path is None:
        return {
            "ok": True,
            "ticker": tk,
            "updated": False,
            "cleared": [],
            "added": [],
            "remaining": [],
            "note": map_err or "no_mapping",
        }

    raw_pending = mapping_doc.get("pending_cells")
    existing_pending = sorted(
        {str(c).strip() for c in raw_pending if isinstance(c, str) and str(c).strip()}
    ) if isinstance(raw_pending, list) else []

    rollover_cols_map: dict[str, list[str]] = {}
    if isinstance(coord_map, dict) and isinstance(coord_map.get("rollover_actual_cols"), dict):
        for sh, cols_raw in coord_map["rollover_actual_cols"].items():
            cleaned = [str(c).strip().upper() for c in (cols_raw or ()) if isinstance(c, str) and str(c).strip()]
            if cleaned:
                rollover_cols_map[str(sh)] = cleaned

    if not existing_pending and not rollover_cols_map:
        return {
            "ok": True,
            "ticker": tk,
            "updated": False,
            "cleared": [],
            "added": [],
            "remaining": [],
        }

    scripts_dir = Path(__file__).resolve().parent
    map_coord_str_fn: Any = None
    map_coord_fn: Any = None
    has_cm_ops = bool(isinstance(coord_map, dict) and coord_map.get("ops"))
    if has_cm_ops:
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        try:
            import model_edit as _me  # lazy local import

            map_coord_str_fn = _me.map_coord_str
            map_coord_fn = _me.map_coord
        except Exception:
            map_coord_str_fn = None
            map_coord_fn = None

    touched_by_sheet: dict[str, set[str]] = {}
    has_coord_map = isinstance(coord_map, dict)
    if has_coord_map:
        for key in ("touched_cells", "rollover_actual_cells"):
            raw_map = coord_map.get(key)
            if isinstance(raw_map, dict):
                for sh, coords in raw_map.items():
                    s_set = touched_by_sheet.setdefault(str(sh), set())
                    for c in coords or ():
                        if isinstance(c, str) and c.strip():
                            s_set.add(c.strip().upper())

    sheets_fp = fingerprint.get("sheets") if isinstance(fingerprint, dict) else {}
    if not isinstance(sheets_fp, dict):
        sheets_fp = {}

    def _cell_is_confirmed_actual(sh_name: str, sh_data: dict[str, Any], col_l: str, coord: str) -> bool:
        p_axis = sh_data.get("period_axis") if isinstance(sh_data.get("period_axis"), dict) else {}
        cols_map = p_axis.get("columns") if isinstance(p_axis.get("columns"), dict) else {}
        col_meta = cols_map.get(col_l)
        if not isinstance(col_meta, dict) or bool(col_meta.get("is_forecast", True)):
            return False
        cells_map = sh_data.get("cells") if isinstance(sh_data.get("cells"), dict) else {}
        cmeta = cells_map.get(coord)
        if not isinstance(cmeta, dict):
            return False
        formula_val = cmeta.get("formula")
        cat = str(cmeta.get("category") or "").strip().lower()
        subcat = str(cmeta.get("subcategory") or "").strip().lower()
        cval = _normalize_number(cmeta.get("cached_value"))
        is_actual_const = (
            (formula_val is None or str(formula_val).strip() == "")
            and cat != "formula"
            and subcat not in ("driver_input", "consensus_snapshot", "hist_estimate", "guidance_input")
            and cval is not None
        )
        if not is_actual_const:
            return False
        if has_coord_map:
            return coord in touched_by_sheet.get(sh_name, set())
        return True

    cleared: list[str] = []
    added: set[str] = set()
    remaining: set[str] = set()
    coord_re = re.compile(r"^([A-Za-z]+)(\d+)$")

    # Part A: Migrate & re-evaluate existing pending_cells ONCE via cumulative coord_map
    for raw_ref in existing_pending:
        if "!" not in raw_ref:
            remaining.add(raw_ref)
            continue
        sh_name, raw_coord = raw_ref.split("!", 1)
        sh_name = sh_name.strip()
        orig_coord = raw_coord.strip().upper()
        eff_coord = orig_coord
        if has_cm_ops and map_coord_str_fn is not None:
            mapped = map_coord_str_fn(coord_map, sh_name, orig_coord)
            if mapped is None:
                # Row/column was deleted in the final model; drop stale pending ref
                cleared.append(raw_ref)
                continue
            eff_coord = str(mapped).strip().upper()

        eff_ref = f"{sh_name}!{eff_coord}"
        m_c = coord_re.match(eff_coord)
        sh_data = sheets_fp.get(sh_name)
        if not m_c or not isinstance(sh_data, dict):
            remaining.add(eff_ref)
            continue
        col_l = m_c.group(1).upper()
        if _cell_is_confirmed_actual(sh_name, sh_data, col_l, eff_coord):
            cleared.append(raw_ref)
        else:
            remaining.add(eff_ref)

    # Part B: Recompute pending_cells for columns rolled over in this round (final-model coords)
    if rollover_cols_map:
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        import model_basis  # lazy local import

        mb_doc = mapping_doc.get("model_basis") if isinstance(mapping_doc.get("model_basis"), dict) else {}
        doc_pct_storage = (
            model_basis.normalize_percent_storage(mb_doc.get("percent_storage")) or "fraction"
        )
        all_map_rows = [
            r for r in (mapping_doc.get("rows") or [])
            if isinstance(r, dict) and str(r.get("role") or "fill").strip().lower() == "fill"
        ]
        existing_set = set(existing_pending)
        for sh_name, col_letters in rollover_cols_map.items():
            sh_data = sheets_fp.get(sh_name)
            if not isinstance(sh_data, dict):
                continue
            sh_fill_rows = [r for r in all_map_rows if str(r.get("sheet") or "").strip() == sh_name]
            if not sh_fill_rows:
                continue
            p_axis = sh_data.get("period_axis") if isinstance(sh_data.get("period_axis"), dict) else {}
            cols_map = p_axis.get("columns") if isinstance(p_axis.get("columns"), dict) else {}
            actual_cols = [
                {"col": cl, **(cm if isinstance(cm, dict) else {})}
                for cl, cm in cols_map.items()
                if isinstance(cm, dict) and not bool(cm.get("is_forecast", True))
            ]
            mrows = _extract_model_rows(sh_name, sh_data, actual_cols, doc_pct_storage, warnings=[])
            mrows_by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for mr in mrows:
                mrows_by_key[mr["row_key"]].append(mr)

            matched_row_nums: set[int] = {
                int(mr["row_hint"]) for mr in mrows if mr.get("role") == "fill" and isinstance(mr.get("row_hint"), int)
            }
            for r in sh_fill_rows:
                rk = str(r.get("row_key") or "")
                hits = mrows_by_key.get(rk) or []
                if len(hits) == 1:
                    matched_row_nums.add(int(hits[0]["row_hint"]))
                else:
                    raw_hint = r.get("row_hint")
                    eff_hint: int | None = int(raw_hint) if isinstance(raw_hint, int) else None
                    if eff_hint is not None and has_cm_ops and map_coord_fn is not None:
                        shifted = map_coord_fn(coord_map, sh_name, eff_hint, 1)
                        eff_hint = shifted[0] if shifted is not None else None
                    if eff_hint is not None:
                        matched_row_nums.add(eff_hint)

            for col_l in col_letters:
                col_meta = cols_map.get(col_l)
                if not isinstance(col_meta, dict) or bool(col_meta.get("is_forecast", True)):
                    continue
                for rn in sorted(matched_row_nums):
                    coord = f"{col_l}{rn}"
                    if not _cell_is_confirmed_actual(sh_name, sh_data, col_l, coord):
                        ref = f"{sh_name}!{coord}"
                        if ref not in remaining:
                            remaining.add(ref)
                            if ref not in existing_set:
                                added.add(ref)

    sorted_remaining = sorted(remaining)
    updated = sorted_remaining != existing_pending
    if updated and eff_mapping_path.is_file():
        updated_doc = dict(mapping_doc)
        if sorted_remaining:
            updated_doc["pending_cells"] = sorted_remaining
        else:
            updated_doc.pop("pending_cells", None)
        try:
            current_digest = hashlib.sha256(eff_mapping_path.read_bytes()).hexdigest()
        except OSError:
            current_digest = None
        if read_digest is None or current_digest != read_digest:
            return {
                "ok": False,
                "ticker": tk,
                "updated": False,
                "cleared": [],
                "added": [],
                "remaining": existing_pending,
                "error": "mapping.json changed since it was read; pending_cells left as is",
            }
        tmp_mp = eff_mapping_path.with_name(f".{eff_mapping_path.name}.{os.getpid()}.tmp")
        tmp_mp.write_text(json.dumps(updated_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp_mp, eff_mapping_path)

    return {
        "ok": True,
        "ticker": tk,
        "updated": updated,
        "cleared": sorted(cleared),
        "added": sorted(added),
        "remaining": sorted_remaining,
    }


def check_prefill_applied(
    *,
    model_path: Path,
    plan_path: Path,
    coord_map: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Determine at delivery whether at least one numeric prefill cell from
    ``plan_path`` still holds its prefilled value in the final ``model_path``."""
    try:
        plan_doc = _load_json_file(plan_path)
    except Exception as exc:
        return {
            "ok": False,
            "used": False,
            "matched_cells": 0,
            "total_planned_cells": 0,
            "reason": f"读取预填计划失败：{exc}",
        }
    if not isinstance(plan_doc, dict) or not isinstance(plan_doc.get("cell_edits"), list):
        return {
            "ok": False,
            "used": False,
            "matched_cells": 0,
            "total_planned_cells": 0,
            "reason": "预填计划格式无效（缺少 cell_edits）",
        }

    numeric_edits: list[tuple[str, str, float]] = []
    for edit in plan_doc["cell_edits"]:
        if not isinstance(edit, dict):
            continue
        sh_name = str(edit.get("sheet") or "").strip()
        cell_ref = str(edit.get("cell") or "").strip().upper()
        val_num = _normalize_number(edit.get("value"))
        if sh_name and cell_ref and val_num is not None:
            numeric_edits.append((sh_name, cell_ref, val_num))

    if not numeric_edits:
        return {
            "ok": True,
            "used": False,
            "matched_cells": 0,
            "total_planned_cells": 0,
            "reason": "预填计划不包含数值单元格写入",
        }

    scripts_dir = Path(__file__).resolve().parent
    map_coord_str_fn: Any = None
    has_cm_ops = bool(isinstance(coord_map, dict) and coord_map.get("ops"))
    if has_cm_ops:
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        try:
            import model_edit as _me  # lazy local import

            map_coord_str_fn = _me.map_coord_str
        except Exception:
            map_coord_str_fn = None

    try:
        import openpyxl  # lazy local import

        wb = openpyxl.load_workbook(model_path, data_only=False)
    except Exception as exc:
        return {
            "ok": False,
            "used": False,
            "matched_cells": 0,
            "total_planned_cells": len(numeric_edits),
            "reason": f"读取最终模型失败：{exc}",
        }

    matched = 0
    try:
        for sh_name, orig_coord, planned_val in numeric_edits:
            if sh_name not in wb.sheetnames:
                continue
            eff_coord = orig_coord
            if has_cm_ops and map_coord_str_fn is not None:
                mapped = map_coord_str_fn(coord_map, sh_name, orig_coord)
                if mapped is None:
                    continue
                eff_coord = str(mapped).strip().upper()
            raw_val = wb[sh_name][eff_coord].value
            if isinstance(raw_val, str) and raw_val.strip().startswith("="):
                continue
            actual_val = _normalize_number(raw_val)
            if actual_val is None:
                continue
            tol = max(1e-9, 1e-6 * max(1.0, abs(planned_val)))
            if abs(actual_val - planned_val) <= tol:
                matched += 1
    finally:
        wb.close()

    used = matched > 0
    return {
        "ok": True,
        "used": used,
        "matched_cells": matched,
        "total_planned_cells": len(numeric_edits),
        "reason": None if used else "最终模型未保留预填计划写入的数值",
    }


def _render_verify_section(
    *,
    periods_labels: list[str],
    items: list[dict[str, Any]],
    warnings: list[str],
    note_msg: str | None = None,
) -> str:
    matched = sum(1 for it in items if it["status"] == "match")
    mismatched = sum(1 for it in items if it["status"] == "mismatch")
    uncalc = sum(1 for it in items if it["status"] == "uncalculated")
    missing = sum(1 for it in items if it["status"] in ("missing_disclosed", "currency_mismatch", "missing_scale", "row_missing"))

    lines: list[str] = [f"## 合计行比对结果（verify，期间：{', '.join(periods_labels) if periods_labels else '-'}）"]
    if note_msg:
        lines.append(f"- {note_msg}")
    else:
        lines.append(
            f"- 共核对 **{len(items)}** 项：吻合 **{matched}**、差异 **{mismatched}**、未复算 **{uncalc}**、缺失/跳过 **{missing}**（仅作提示，不阻断流程）。"
        )
    if items:
        lines.append("")
        lines.append("| 工作表 | 单元格 | 合计/核对行 | 期间 | 模型计算值 | 披露合计数 | 差异 | 结论 |")
        lines.append("| --- | --- | --- | --- | ---: | ---: | ---: | --- |")
        for it in items:
            mv = f"{it['model_value']:g}" if it.get("model_value") is not None else "-"
            dv = f"{it['disclosed_value']:g}" if it.get("disclosed_value") is not None else "-"
            df = f"{it['diff']:+g}" if it.get("diff") is not None else "-"
            status_cn = {
                "match": "吻合",
                "mismatch": "差异（请核对明细/符号/映射）",
                "uncalculated": "未复算/无缓存值",
                "missing_disclosed": "快照无对应披露数",
                "currency_mismatch": "币种不同",
                "missing_scale": "缺少量纲",
                "row_missing": "模型未找到该行",
            }.get(it["status"], it["status"])
            lines.append(
                f"| {it['sheet']} | {it.get('cell') or '-'} | {it['label']} | {it['period']} | "
                f"{mv} | {dv} | {df} | {status_cn} |"
            )
    if warnings:
        lines.append("")
        for w in warnings:
            lines.append(f"- 提示：{w}")
    return "\n".join(lines).rstrip() + "\n"


def _upsert_verify_section_in_report(report_path: Path, ticker: str, verify_section_md: str) -> None:
    """Append or replace the ``## 合计行比对结果`` section in ``report_path``."""
    report_path.parent.mkdir(parents=True, exist_ok=True)
    if not report_path.is_file():
        content = f"# Actuals Autofill Report ({ticker})\n\n" + verify_section_md
        report_path.write_text(content, encoding="utf-8")
        return

    existing = report_path.read_text(encoding="utf-8")
    marker = "## 合计行比对结果"
    idx = existing.find(marker)
    if idx != -1:
        after = existing[idx + len(marker) :]
        next_h = re.search(r"\n## ", after)
        if next_h is not None:
            end_idx = idx + len(marker) + next_h.start() + 1
            updated = existing[:idx].rstrip() + "\n\n" + verify_section_md.rstrip() + "\n\n" + existing[end_idx:].lstrip()
        else:
            updated = existing[:idx].rstrip() + "\n\n" + verify_section_md.rstrip() + "\n"
    else:
        updated = existing.rstrip() + "\n\n" + verify_section_md.rstrip() + "\n"
    report_path.write_text(updated, encoding="utf-8")


def run_verify(
    *,
    workspace_dir: Path,
    ticker: str,
    fingerprint: dict[str, Any],
    periods_args: list[str] | None = None,
    snapshots_args: list[str] | None = None,
    mapping_path: Path | None = None,
) -> dict[str, Any]:
    """Compare recalculated ``role: check`` rows in candidate workbook against disclosed totals (§7.1).

    Advisory only: never modifies the workbook and never fails on discrepancies.
    """
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import model_basis  # lazy local import

    tk = str(ticker or "").strip().upper()
    if not tk:
        raise ValueError("ticker must be non-empty")

    loaded_snapshots, warnings = _load_snapshots(
        workspace_dir=workspace_dir,
        ticker=tk,
        snapshots_args=snapshots_args,
    )
    if not loaded_snapshots:
        sec_md = _render_verify_section(
            periods_labels=list(periods_args or []),
            items=[],
            warnings=warnings,
            note_msg="暂无披露快照，跳过合计行核对。",
        )
        return {
            "ok": True,
            "ticker": tk,
            "periods": list(periods_args or []),
            "checked": 0,
            "matched": 0,
            "mismatched": 0,
            "uncalculated": 0,
            "missing_disclosed": 0,
            "items": [],
            "section_md": sec_md,
            "warnings": warnings,
        }

    mapping_doc, eff_mapping_path, map_err = _load_mapping_file_for_autofill(workspace_dir, tk, mapping_path)
    if mapping_doc is None:
        sec_md = _render_verify_section(
            periods_labels=list(periods_args or []),
            items=[],
            warnings=warnings,
            note_msg=f"{map_err or '未找到映射文件'}，跳过合计行核对。",
        )
        return {
            "ok": True,
            "ticker": tk,
            "periods": list(periods_args or []),
            "checked": 0,
            "matched": 0,
            "mismatched": 0,
            "uncalculated": 0,
            "missing_disclosed": 0,
            "items": [],
            "section_md": sec_md,
            "warnings": warnings,
        }

    check_rows = [
        r
        for r in (mapping_doc.get("rows") or [])
        if isinstance(r, dict)
        and str(r.get("role") or "") == "check"
        and str(r.get("status") or "") == "confirmed"
        and (r.get("sources") or [])
    ]
    if not check_rows:
        sec_md = _render_verify_section(
            periods_labels=list(periods_args or []),
            items=[],
            warnings=warnings,
            note_msg="映射中没有已确认的 role=check 核对行。",
        )
        return {
            "ok": True,
            "ticker": tk,
            "periods": list(periods_args or []),
            "checked": 0,
            "matched": 0,
            "mismatched": 0,
            "uncalculated": 0,
            "missing_disclosed": 0,
            "items": [],
            "section_md": sec_md,
            "warnings": warnings,
        }

    indexed_snapshots = _preindex_snapshots(loaded_snapshots)
    snap_fyes = [
        int(s["data"]["fiscal_year_end_month"])
        for s in loaded_snapshots
        if isinstance(s["data"].get("fiscal_year_end_month"), int)
        and 1 <= int(s["data"]["fiscal_year_end_month"]) <= 12
    ]
    snapshot_fye: int | None = snap_fyes[-1] if snap_fyes else None
    mb_doc = mapping_doc.get("model_basis") if isinstance(mapping_doc.get("model_basis"), dict) else {}
    mb_doc_fye = mb_doc.get("fiscal_year_end_month")
    doc_pct_storage = (
        model_basis.normalize_percent_storage(mb_doc.get("percent_storage")) or "fraction"
    )
    default_fye = (
        int(mb_doc_fye)
        if isinstance(mb_doc_fye, int) and not isinstance(mb_doc_fye, bool) and 1 <= mb_doc_fye <= 12
        else (snapshot_fye if snapshot_fye is not None else 12)
    )

    eff_periods_args = list(periods_args or [])
    if not eff_periods_args:
        latest_snap_period = str(loaded_snapshots[-1].get("period") or "").strip()
        if latest_snap_period:
            eff_periods_args = [latest_snap_period]

    target_sheets = _select_model_sheets(fingerprint, tk)
    verify_pending_cells: set[str] = {
        f"{pk[0]}!{pk[1]}"
        for raw_ref in (mapping_doc.get("pending_cells") or [])
        if isinstance(raw_ref, str)
        for pk in [_normalize_pending_cell_key(raw_ref)]
        if pk is not None
    }
    items: list[dict[str, Any]] = []
    matched_period_labels: list[str] = []

    for sname in target_sheets:
        sheet_checks = [r for r in check_rows if str(r.get("sheet") or "") == sname]
        if not sheet_checks:
            continue
        try:
            sh_data = (fingerprint.get("sheets") or {}).get(sname) or {}
            p_axis = sh_data.get("period_axis") or {}
            cells = sh_data.get("cells") or {}
            resolved = model_basis.resolve_model_basis(workspace_dir, tk, sname, fingerprint)
            mb_sheets = mb_doc.get("sheets") if isinstance(mb_doc.get("sheets"), dict) else {}
            _, map_sheet_basis = model_basis._find_sheet_entry(mb_sheets, sname)

            eff_ccy = resolved.get("currency")
            eff_scale = resolved.get("unit_scale")
            if resolved.get("status") == "unknown" and isinstance(map_sheet_basis, dict) and str(map_sheet_basis.get("status") or "").lower() == "confirmed":
                eff_ccy = map_sheet_basis.get("currency")
                eff_scale = map_sheet_basis.get("unit_scale")

            hdr_fy_explicit = bool(p_axis.get("fiscal_year_end_explicit")) and p_axis.get("fiscal_year_end_month") is not None
            explicit_decl_fye = _get_explicitly_declared_fye(workspace_dir, tk, sheet=sname)
            if explicit_decl_fye is not None:
                eff_fye = explicit_decl_fye
            elif hdr_fy_explicit:
                eff_fye = int(p_axis["fiscal_year_end_month"])
            elif snapshot_fye is not None:
                eff_fye = snapshot_fye
            else:
                eff_fye = default_fye

            eff_pct_storage = (
                model_basis.normalize_percent_storage(resolved.get("percent_storage")) or doc_pct_storage
            )
            period_specs, p_warns = _expand_period_specs(eff_periods_args, eff_fye)
            warnings.extend(p_warns)

            cols = _extract_sheet_columns(sh_data, eff_fye, sheet_name=sname, warnings=warnings)
            target_pairs, amb_v = _match_target_columns(cols, period_specs, fye_month=eff_fye)
            for amb in amb_v:
                warnings.append(f"工作表 {sname}：{amb['reason']}")
            actual_cols = [c for c in cols if not c["is_forecast"]]
            mrows = _extract_model_rows(sname, sh_data, actual_cols, eff_pct_storage, warnings=warnings)
            mrows_by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for mr in mrows:
                mrows_by_key[mr["row_key"]].append(mr)

            for pspec, tcol in target_pairs:
                tcol_l = tcol["col"]
                per_label = pspec["canonical"]
                if per_label not in matched_period_labels:
                    matched_period_labels.append(per_label)

                for r in sheet_checks:
                    rk = str(r.get("row_key") or "")
                    lbl = str(r.get("label") or "")
                    fp_hits = mrows_by_key.get(rk) or []
                    mr: dict[str, Any] | None = None
                    if len(fp_hits) == 1:
                        mr = fp_hits[0]
                    elif len(fp_hits) > 1:
                        hint = r.get("row_hint")
                        by_hint = [m for m in fp_hits if m["row_hint"] == hint]
                        if len(by_hint) == 1:
                            mr = by_hint[0]
                    if mr is None:
                        items.append(
                            {
                                "sheet": sname,
                                "cell": None,
                                "row_key": rk,
                                "label": lbl,
                                "period": per_label,
                                "model_value": None,
                                "disclosed_value": None,
                                "diff": None,
                                "rel_diff": None,
                                "status": "row_missing",
                            }
                        )
                        continue

                    row_num = int(mr["row_hint"])
                    coord = f"{tcol_l}{row_num}"
                    cmeta = cells.get(coord)
                    model_val = _normalize_number(cmeta.get("cached_value")) if isinstance(cmeta, dict) else None

                    val_res = _resolve_value_for_row_period(
                        row_rec=r,
                        target_col=tcol,
                        eff_fye=eff_fye,
                        sheet_currency=eff_ccy,
                        sheet_scale=eff_scale,
                        doc_percent_storage=eff_pct_storage,
                        indexed_snapshots=indexed_snapshots,
                        model_row_actuals=mr.get("actual_values") or [],
                        pending_cells=verify_pending_cells,
                    )
                    if val_res["status"] != "ok":
                        st_map = {
                            "currency_mismatch": "currency_mismatch",
                            "missing_scale": "missing_scale",
                        }
                        items.append(
                            {
                                "sheet": sname,
                                "cell": coord,
                                "row_key": rk,
                                "label": lbl,
                                "period": per_label,
                                "model_value": float(model_val) if model_val is not None else None,
                                "disclosed_value": None,
                                "diff": None,
                                "rel_diff": None,
                                "status": st_map.get(val_res["status"], "missing_disclosed"),
                            }
                        )
                        continue

                    disc_val = float(val_res["write_value"])
                    if model_val is None:
                        items.append(
                            {
                                "sheet": sname,
                                "cell": coord,
                                "row_key": rk,
                                "label": lbl,
                                "period": per_label,
                                "model_value": None,
                                "disclosed_value": disc_val,
                                "diff": None,
                                "rel_diff": None,
                                "status": "uncalculated",
                            }
                        )
                        continue

                    f_mv = float(model_val)
                    diff = round(f_mv - disc_val, 6)
                    rel_diff = round(abs(diff) / max(abs(disc_val), 1e-9), 6) if abs(disc_val) > 1e-9 else 0.0
                    vkind = str(r.get("value_kind") or "money")
                    raw_d = val_res.get("disclosed_value")
                    if vkind == "percent":
                        pct_st = model_basis.normalize_percent_storage(
                            r.get("percent_storage") or eff_pct_storage
                        ) or "fraction"
                        mult = 100.0 if pct_st == "points" else 1.0
                        base_tol = (
                            0.005 if (raw_d is not None and float(raw_d).is_integer()) else 0.001
                        ) * mult
                        tol = max(abs(disc_val) * 0.005, base_tol)
                    elif vkind == "per_share":
                        tol = max(abs(disc_val) * 0.005, 0.01)
                    else:
                        tol = max(abs(disc_val) * 0.005, 1.0)

                    status = "match" if abs(diff) <= tol else "mismatch"
                    items.append(
                        {
                            "sheet": sname,
                            "cell": coord,
                            "row_key": rk,
                            "label": lbl,
                            "period": per_label,
                            "model_value": f_mv,
                            "disclosed_value": disc_val,
                            "diff": diff,
                            "rel_diff": rel_diff,
                            "status": status,
                            "source_id": val_res.get("source_id"),
                        }
                    )
        except Exception as exc:
            warnings.append(f"sheet {sname}: verify skipped due to error ({exc})")

    sec_md = _render_verify_section(
        periods_labels=matched_period_labels or eff_periods_args,
        items=items,
        warnings=warnings,
    )
    return {
        "ok": True,
        "ticker": tk,
        "periods": matched_period_labels or eff_periods_args,
        "checked": len(items),
        "matched": sum(1 for it in items if it["status"] == "match"),
        "mismatched": sum(1 for it in items if it["status"] == "mismatch"),
        "uncalculated": sum(1 for it in items if it["status"] == "uncalculated"),
        "missing_disclosed": sum(
            1 for it in items if it["status"] in ("missing_disclosed", "currency_mismatch", "missing_scale", "row_missing")
        ),
        "items": items,
        "section_md": sec_md,
        "warnings": warnings,
    }


def _resolve_model_path_from_models_json(workspace_dir: Path) -> Path | None:
    models_json = workspace_dir / "data" / "models.json"
    if not models_json.is_file():
        return None
    try:
        doc = _load_json_file(models_json)
    except Exception:
        return None
    if not isinstance(doc, dict):
        return None
    versions = doc.get("versions")
    if not isinstance(versions, list) or not versions:
        return None
    cur_id = str(doc.get("current") or "").strip()
    chosen: dict[str, Any] | None = None
    if cur_id:
        for v in versions:
            if isinstance(v, dict) and str(v.get("id") or "").strip() == cur_id:
                chosen = v
                break
    if chosen is None:
        for v in reversed(versions):
            if isinstance(v, dict) and v.get("path"):
                chosen = v
                break
    if chosen is None or not chosen.get("path"):
        return None
    p = Path(str(chosen["path"])).expanduser()
    return p.resolve() if p.is_absolute() else (workspace_dir / p).resolve()


def build_status(
    *,
    workspace_dir: Path,
    ticker: str,
    model_path: Path | None = None,
    fingerprint: dict[str, Any] | None = None,
    mapping_path: Path | None = None,
) -> dict[str, Any]:
    """Compute model freshness (``actuals_through``), ``basis``, and ``mapping`` counts (§9.3)."""
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import model_basis  # lazy local import

    tk = str(ticker or "").strip().upper()
    if not tk:
        raise ValueError("ticker must be non-empty")

    eff_model_path = model_path
    if eff_model_path is None:
        eff_model_path = _resolve_model_path_from_models_json(workspace_dir)

    if fingerprint is None:
        if eff_model_path is None or not eff_model_path.is_file():
            raise FileNotFoundError(
                "Model workbook not found (pass --model or register current version in data/models.json)"
            )
        import model_fingerprint  # lazy local import

        fingerprint = model_fingerprint.build_fingerprint(eff_model_path, ticker=tk)

    if eff_model_path is not None and eff_model_path.is_file():
        model_rel = _rel_workspace_path(eff_model_path, workspace_dir)
        model_sha = _file_sha256(eff_model_path)
    else:
        src_p = fingerprint.get("source_path")
        model_rel = _rel_workspace_path(Path(str(src_p)), workspace_dir) if src_p else None
        model_sha = str(fingerprint.get("source_sha256") or "") or None

    mapping_doc, _, _ = _load_mapping_file_for_autofill(workspace_dir, tk, mapping_path)
    mb_doc = mapping_doc.get("model_basis") if isinstance(mapping_doc, dict) and isinstance(mapping_doc.get("model_basis"), dict) else {}

    target_sheets = _select_model_sheets(fingerprint, tk)
    primary_sheet = target_sheets[0] if target_sheets else model_basis._select_target_model_sheet(fingerprint, tk)

    basis_out: dict[str, Any] = {"currency": None, "unit_scale": None, "status": "unknown"}
    actuals_through: dict[str, str] | None = None

    if primary_sheet:
        resolved = model_basis.resolve_model_basis(workspace_dir, tk, primary_sheet, fingerprint)
        basis_out = {
            "currency": resolved.get("currency"),
            "unit_scale": resolved.get("unit_scale"),
            "status": resolved.get("status") or "unknown",
        }
        sh_data = (fingerprint.get("sheets") or {}).get(primary_sheet) or {}
        p_axis = sh_data.get("period_axis") or {}
        hdr_fy_explicit = bool(p_axis.get("fiscal_year_end_explicit")) and p_axis.get("fiscal_year_end_month") is not None
        explicit_decl_fye = _get_explicitly_declared_fye(workspace_dir, tk)
        mb_fye = mb_doc.get("fiscal_year_end_month")
        if explicit_decl_fye is not None:
            eff_fye = explicit_decl_fye
        elif hdr_fy_explicit:
            eff_fye = int(p_axis["fiscal_year_end_month"])
        elif isinstance(mb_fye, int) and not isinstance(mb_fye, bool) and 1 <= mb_fye <= 12:
            eff_fye = int(mb_fye)
        else:
            eff_fye = int(resolved.get("fiscal_year_end_month") or 12)

        cols = _extract_sheet_columns(sh_data, eff_fye)
        actual_cols = [c for c in cols if not c["is_forecast"]]
        actual_q = [c for c in actual_cols if c["kind"] == "quarter"]
        actual_a = [c for c in actual_cols if c["kind"] == "annual"]
        last_col: dict[str, Any] | None = None
        if actual_q:
            last_col = max(actual_q, key=lambda c: (c["end_date"], c["col_index"]))
        elif actual_a:
            last_col = max(actual_a, key=lambda c: (c["end_date"], c["col_index"]))
        if last_col is not None:
            actuals_through = {
                "period": _date_to_fiscal_period(last_col["end_date"], last_col["kind"], eff_fye),
                "period_end": last_col["end_date"].isoformat(),
            }

    mapping_counts = {"confirmed": 0, "pending": 0, "skip": 0}
    if isinstance(mapping_doc, dict) and isinstance(mapping_doc.get("rows"), list):
        for r in mapping_doc["rows"]:
            if not isinstance(r, dict):
                continue
            st = str(r.get("status") or "").strip().lower()
            if st == "confirmed":
                mapping_counts["confirmed"] += 1
            elif st == "skip":
                mapping_counts["skip"] += 1
            else:
                mapping_counts["pending"] += 1

    return {
        "ticker": tk,
        "model_path": model_rel,
        "model_sha256": model_sha,
        "actuals_through": actuals_through,
        "basis": basis_out,
        "mapping": mapping_counts,
    }


def _resolve_workspace_file_arg(raw_path: str | None, workspace_dir: Path) -> Path | None:
    if not raw_path:
        return None
    p = Path(raw_path).expanduser()
    if p.is_absolute():
        return p.resolve()
    ws_p = (workspace_dir / p).resolve()
    return ws_p if ws_p.exists() else p.resolve()


def _cmd_plan(args: argparse.Namespace) -> int:
    workspace_dir = Path(args.workspace_dir).expanduser().resolve()
    out_path = (
        Path(args.out).expanduser()
        if args.out
        else default_plan_path(workspace_dir, args.ticker)
    )
    if not out_path.is_absolute():
        out_path = (workspace_dir / out_path).resolve()
    else:
        out_path = out_path.resolve()

    if args.report:
        rep_path = Path(args.report).expanduser()
        rep_path = rep_path.resolve() if rep_path.is_absolute() else (workspace_dir / rep_path).resolve()
    else:
        rep_path = default_fill_report_path(workspace_dir, args.ticker)

    mapping_p = _resolve_workspace_file_arg(args.mapping, workspace_dir) if args.mapping else None
    model_p = _resolve_workspace_file_arg(args.model, workspace_dir) if args.model else None
    fp_p = _resolve_workspace_file_arg(args.fingerprint, workspace_dir) if args.fingerprint else None

    try:
        fp = _load_fingerprint_for_map(
            fingerprint_path=str(fp_p) if fp_p else None,
            model_path=str(model_p) if model_p else None,
            ticker=args.ticker,
        )
        result = build_plan(
            workspace_dir=workspace_dir,
            ticker=args.ticker,
            fingerprint=fp,
            periods_args=args.periods or None,
            snapshots_args=args.snapshots or None,
            mapping_path=mapping_p,
            mode=args.mode,
        )
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    rep_path.parent.mkdir(parents=True, exist_ok=True)
    rep_path.write_text(result["report_md"], encoding="utf-8")
    report_rel = _rel_workspace_path(rep_path, workspace_dir)

    if result.get("skipped") or result.get("plan") is None:
        summary = {
            "ok": True,
            "skipped": True,
            "reason": result.get("reason") or "no_cells_to_fill",
            "plan_path": None,
            "report_path": report_rel,
            "ticker": str(args.ticker or "").strip().upper(),
            "filled_cells": 0,
            "derived_cells": 0,
            "pending_items": result.get("pending_items", 0),
            "skipped_same_value": result.get("skipped_same_value", 0),
            "conflict_existing_value": result.get("conflict_existing_value", 0),
            "warnings": len(result.get("warnings") or []),
        }
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    out_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(result["plan"], indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    tmp_path = out_path.with_name(f".{out_path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(rendered, encoding="utf-8")
    os.replace(tmp_path, out_path)

    summary = {
        "ok": True,
        "skipped": False,
        "plan_path": _rel_workspace_path(out_path, workspace_dir),
        "report_path": report_rel,
        "ticker": str(args.ticker or "").strip().upper(),
        "periods": result.get("periods") or [],
        "period_end": result.get("period_end"),
        "filled_cells": result["filled_cells"],
        "derived_cells": result["derived_cells"],
        "pending_items": result["pending_items"],
        "skipped_same_value": result["skipped_same_value"],
        "conflict_existing_value": result["conflict_existing_value"],
        "warnings": len(result.get("warnings") or []),
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    workspace_dir = Path(args.workspace_dir).expanduser().resolve()
    if args.report:
        rep_path = Path(args.report).expanduser()
        rep_path = rep_path.resolve() if rep_path.is_absolute() else (workspace_dir / rep_path).resolve()
    else:
        rep_path = default_fill_report_path(workspace_dir, args.ticker)

    mapping_p = _resolve_workspace_file_arg(args.mapping, workspace_dir) if args.mapping else None
    model_p = _resolve_workspace_file_arg(args.model, workspace_dir) if args.model else None
    fp_p = _resolve_workspace_file_arg(args.fingerprint, workspace_dir) if args.fingerprint else None

    try:
        fp = _load_fingerprint_for_map(
            fingerprint_path=str(fp_p) if fp_p else None,
            model_path=str(model_p) if model_p else None,
            ticker=args.ticker,
        )
        result = run_verify(
            workspace_dir=workspace_dir,
            ticker=args.ticker,
            fingerprint=fp,
            periods_args=args.periods or None,
            snapshots_args=args.snapshots or None,
            mapping_path=mapping_p,
        )
    except Exception as exc:
        # Advisory-only (§7.1): record notice and return 0 without blocking workflow
        tk = str(args.ticker or "").strip().upper()
        notice_md = _render_verify_section(
            periods_labels=list(args.periods or []),
            items=[],
            warnings=[str(exc)],
            note_msg=f"合计行核对未能执行（{exc}），仅作提示，不阻断流程。",
        )
        _upsert_verify_section_in_report(rep_path, tk, notice_md)
        print(
            json.dumps(
                {
                    "ok": True,
                    "ticker": tk,
                    "report_path": _rel_workspace_path(rep_path, workspace_dir),
                    "checked": 0,
                    "matched": 0,
                    "mismatched": 0,
                    "warning": str(exc),
                },
                ensure_ascii=False,
            )
        )
        return 0

    _upsert_verify_section_in_report(rep_path, result["ticker"], result["section_md"])
    summary = {
        "ok": True,
        "ticker": result["ticker"],
        "periods": result["periods"],
        "report_path": _rel_workspace_path(rep_path, workspace_dir),
        "checked": result["checked"],
        "matched": result["matched"],
        "mismatched": result["mismatched"],
        "uncalculated": result["uncalculated"],
        "missing_disclosed": result["missing_disclosed"],
        "items": result["items"],
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def _cmd_check_applied(args: argparse.Namespace) -> int:
    workspace_dir = Path(args.workspace_dir).expanduser().resolve()
    model_p = _resolve_workspace_file_arg(args.model, workspace_dir) if args.model else None
    plan_p = _resolve_workspace_file_arg(args.plan, workspace_dir) if args.plan else None
    cm_p = _resolve_workspace_file_arg(args.coord_map, workspace_dir) if args.coord_map else None

    if model_p is None or not model_p.is_file():
        print(json.dumps({"ok": False, "used": False, "reason": "最终模型文件不存在"}, ensure_ascii=False))
        return 0
    if plan_p is None or not plan_p.is_file():
        print(json.dumps({"ok": False, "used": False, "reason": "预填计划文件不存在"}, ensure_ascii=False))
        return 0
    cm_doc: dict[str, Any] | None = None
    if cm_p is not None and cm_p.is_file():
        try:
            loaded_cm = _load_json_file(cm_p)
            if isinstance(loaded_cm, dict):
                cm_doc = loaded_cm
        except Exception:
            cm_doc = None
    out = check_prefill_applied(model_path=model_p, plan_path=plan_p, coord_map=cm_doc)
    print(json.dumps(out, ensure_ascii=False))
    return 0


def _cmd_reconcile_pending(args: argparse.Namespace) -> int:
    workspace_dir = Path(args.workspace_dir).expanduser().resolve()
    mapping_p = _resolve_workspace_file_arg(args.mapping, workspace_dir) if args.mapping else None
    model_p = _resolve_workspace_file_arg(args.model, workspace_dir) if args.model else None
    fp_p = _resolve_workspace_file_arg(args.fingerprint, workspace_dir) if args.fingerprint else None
    cm_p = _resolve_workspace_file_arg(args.coord_map, workspace_dir) if args.coord_map else None

    try:
        fp = _load_fingerprint_for_map(
            fingerprint_path=str(fp_p) if fp_p else None,
            model_path=str(model_p) if model_p else None,
            ticker=args.ticker,
        )
        cm_doc: dict[str, Any] | None = None
        if cm_p is not None and cm_p.is_file():
            loaded_cm = _load_json_file(cm_p)
            if isinstance(loaded_cm, dict):
                cm_doc = loaded_cm
        out = reconcile_pending_cells(
            workspace_dir=workspace_dir,
            ticker=args.ticker,
            fingerprint=fp,
            coord_map=cm_doc,
            mapping_path=mapping_p,
        )
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 0

    print(json.dumps(out, ensure_ascii=False))
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    workspace_dir = Path(args.workspace_dir).expanduser().resolve()
    model_p = _resolve_workspace_file_arg(args.model, workspace_dir) if args.model else None
    fp_p = _resolve_workspace_file_arg(args.fingerprint, workspace_dir) if args.fingerprint else None
    mapping_p = _resolve_workspace_file_arg(args.mapping, workspace_dir) if args.mapping else None

    try:
        fp: dict[str, Any] | None = None
        if fp_p is not None:
            fp = _load_fingerprint_for_map(fingerprint_path=str(fp_p), model_path=None, ticker=args.ticker)
        out = build_status(
            workspace_dir=workspace_dir,
            ticker=args.ticker,
            model_path=model_p,
            fingerprint=fp,
            mapping_path=mapping_p,
        )
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(out, ensure_ascii=False))
    return 0


# ---------------------------------------------------------------------------
# CLI entry point (snapshot / map / plan / verify / status)
# ---------------------------------------------------------------------------


def _cmd_snapshot(args: argparse.Namespace) -> int:
    workspace_dir = Path(args.workspace_dir).resolve()
    try:
        snapshot = build_snapshot(
            workspace_dir=workspace_dir,
            ticker=args.ticker,
            period=args.period,
            fiscal_year_end_month=args.fiscal_year_end_month,
            company_facts_paths=[Path(p) for p in (args.company_facts or [])],
            financials_paths=[Path(p) for p in (args.financials or [])],
            filings_paths=[Path(p) for p in (args.filings or [])],
            table_paths=[Path(p) for p in (args.table or [])],
            source_paths=[Path(p) for p in (args.source or [])],
            input_dir=Path(args.input_dir) if args.input_dir else None,
        )
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    out_path = Path(args.out) if args.out else default_snapshot_path(workspace_dir, args.ticker, args.period)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(snapshot, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    out_path.write_text(rendered, encoding="utf-8")

    summary = {
        "ok": True,
        "snapshot_path": _rel_workspace_path(out_path, workspace_dir),
        "ticker": snapshot["ticker"],
        "period": snapshot["period"],
        "sources": len(snapshot["sources"]),
        "facts": len(snapshot["facts"]),
        "warnings": len(snapshot["warnings"]),
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="model_actuals_autofill.py",
        description="Structured disclosure snapshot and actuals autofill CLI.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Subcommand: snapshot (implemented in P2 step 2)
    sp_snap = subparsers.add_parser(
        "snapshot",
        help="Normalize local disclosure files into data/actuals/<TICKER>/<PERIOD>.snapshot.json",
    )
    sp_snap.add_argument("--workspace-dir", "--workspace", dest="workspace_dir", default=".", help="Workspace root directory (default: .)")
    sp_snap.add_argument("--ticker", required=True, help="Issuer ticker symbol")
    sp_snap.add_argument("--period", required=True, help="Target disclosure period label (e.g. 2026Q3, FY2025Q4)")
    sp_snap.add_argument(
        "--fiscal-year-end-month",
        type=int,
        default=None,
        help="Fiscal year-end month (1-12; inferred from XBRL if omitted, else null)",
    )
    sp_snap.add_argument("--input-dir", default=None, help="Directory of raw disclosure files to scan")
    sp_snap.add_argument("--company-facts", action="append", default=[], help="Path to normalized company_facts JSON")
    sp_snap.add_argument("--financials", action="append", default=[], help="Path to statement financials JSON")
    sp_snap.add_argument("--filings", action="append", default=[], help="Path to filings list JSON (metadata lookup)")
    sp_snap.add_argument(
        "--table",
        action="append",
        default=[],
        help="Path to press-release/announcement table file (.json with Markdown text, .md, or .html)",
    )
    sp_snap.add_argument(
        "--source",
        action="append",
        default=[],
        help="Generic disclosure file path (auto-classified by structure/extension)",
    )
    sp_snap.add_argument(
        "--out",
        default=None,
        help="Output snapshot path (default: <workspace-dir>/data/actuals/<TICKER>/<PERIOD>.snapshot.json)",
    )
    sp_snap.set_defaults(func=_cmd_snapshot)

    # Subcommand: map (implemented in P2 step 3)
    sp_map = subparsers.add_parser(
        "map",
        help="Map model rows to disclosure concepts/table lines into data/actuals/<TICKER>/mapping.json",
    )
    sp_map.add_argument(
        "--workspace-dir",
        "--workspace",
        dest="workspace_dir",
        default=".",
        help="Workspace root directory (default: .)",
    )
    sp_map.add_argument("--ticker", required=True, help="Issuer ticker symbol")
    sp_map.add_argument("--model", default=None, help="Path to model .xlsx workbook")
    sp_map.add_argument("--fingerprint", default=None, help="Path to model fingerprint JSON")
    sp_map.add_argument(
        "--snapshots",
        action="append",
        default=[],
        help="Snapshot directory or .snapshot.json file (default: <workspace-dir>/data/actuals/<TICKER>/)",
    )
    sp_map.add_argument(
        "--report",
        default=None,
        help="Output path for Markdown mapping report (default: <workspace-dir>/data/actuals/<TICKER>/mapping-report.md)",
    )
    sp_map.add_argument(
        "--out",
        default=None,
        help="Output mapping JSON path (default: <workspace-dir>/data/actuals/<TICKER>/mapping.json)",
    )
    sp_map.set_defaults(func=_cmd_map)

    # Subcommand: plan (implemented in P2 step 4)
    sp_plan = subparsers.add_parser(
        "plan",
        help="Generate model_edit.py edit plan JSON and Markdown fill report (read-only on workbook)",
    )
    sp_plan.add_argument(
        "--workspace-dir",
        "--workspace",
        dest="workspace_dir",
        default=".",
        help="Workspace root directory (default: .)",
    )
    sp_plan.add_argument("--ticker", required=True, help="Issuer ticker symbol")
    sp_plan.add_argument("--model", default=None, help="Path to baseline or candidate .xlsx workbook")
    sp_plan.add_argument("--fingerprint", default=None, help="Path to model fingerprint JSON")
    sp_plan.add_argument(
        "--mapping",
        default=None,
        help="Path to mapping.json (default: <workspace-dir>/data/actuals/<TICKER>/mapping.json)",
    )
    sp_plan.add_argument(
        "--snapshots",
        action="append",
        default=[],
        help="Snapshot directory or .snapshot.json file (default: <workspace-dir>/data/actuals/<TICKER>/)",
    )
    sp_plan.add_argument(
        "--periods",
        action="append",
        default=[],
        help="Target period(s) or range (e.g. FY2026Q3, 2024Q1..2026Q2); repeatable",
    )
    sp_plan.add_argument(
        "--mode",
        choices=["update", "backfill"],
        default="update",
        help="update declares rollover_actual_cols; backfill omits it (default: update)",
    )
    sp_plan.add_argument(
        "--out",
        default=None,
        help="Output edit plan JSON path (default: <workspace-dir>/data/actuals/<TICKER>/actuals_plan.json)",
    )
    sp_plan.add_argument(
        "--report",
        default=None,
        help="Output fill report Markdown path (default: <workspace-dir>/data/actuals/<TICKER>/actuals-fill-report.md)",
    )
    sp_plan.set_defaults(func=_cmd_plan)

    # Subcommand: verify (implemented in P2 step 4)
    sp_verify = subparsers.add_parser(
        "verify",
        help="Compare recalculated check rows against disclosed totals and append to fill report (advisory)",
    )
    sp_verify.add_argument(
        "--workspace-dir",
        "--workspace",
        dest="workspace_dir",
        default=".",
        help="Workspace root directory (default: .)",
    )
    sp_verify.add_argument("--ticker", required=True, help="Issuer ticker symbol")
    sp_verify.add_argument("--model", default=None, help="Path to recalculated candidate .xlsx workbook")
    sp_verify.add_argument("--fingerprint", default=None, help="Path to candidate fingerprint JSON")
    sp_verify.add_argument(
        "--mapping",
        default=None,
        help="Path to mapping.json (default: <workspace-dir>/data/actuals/<TICKER>/mapping.json)",
    )
    sp_verify.add_argument(
        "--snapshots",
        action="append",
        default=[],
        help="Snapshot directory or .snapshot.json file (default: <workspace-dir>/data/actuals/<TICKER>/)",
    )
    sp_verify.add_argument(
        "--periods",
        action="append",
        default=[],
        help="Target period(s) to verify (e.g. FY2026Q3); repeatable",
    )
    sp_verify.add_argument(
        "--coord-map",
        default=None,
        help="Accepted for compatibility (verify never modifies mapping.json; use reconcile-pending at delivery)",
    )
    sp_verify.add_argument(
        "--report",
        default=None,
        help="Fill report Markdown path to append results to (default: <workspace-dir>/data/actuals/<TICKER>/actuals-fill-report.md)",
    )
    sp_verify.set_defaults(func=_cmd_verify)

    # Subcommand: reconcile-pending (settles mapping.json pending_cells once at delivery)
    sp_rec = subparsers.add_parser(
        "reconcile-pending",
        help="Settle mapping.json pending_cells once against the final model and cumulative coord_map",
    )
    sp_rec.add_argument("--workspace-dir", "--workspace", dest="workspace_dir", default=".")
    sp_rec.add_argument("--ticker", required=True)
    sp_rec.add_argument("--model", default=None)
    sp_rec.add_argument("--fingerprint", default=None)
    sp_rec.add_argument("--coord-map", default=None)
    sp_rec.add_argument("--mapping", default=None)
    sp_rec.set_defaults(func=_cmd_reconcile_pending)

    # Subcommand: check-applied (determines at delivery whether prefill values remain in final model)
    sp_chk = subparsers.add_parser(
        "check-applied",
        help="Check whether at least one prefill-planned numeric cell still holds its value in the final model",
    )
    sp_chk.add_argument("--workspace-dir", "--workspace", dest="workspace_dir", default=".")
    sp_chk.add_argument("--model", required=True)
    sp_chk.add_argument("--plan", required=True)
    sp_chk.add_argument("--coord-map", default=None)
    sp_chk.set_defaults(func=_cmd_check_applied)

    # Subcommand: status (implemented in P2 step 4)
    sp_status = subparsers.add_parser(
        "status",
        help="Report model path, sha256, actuals_through freshness, model_basis status, and mapping counts",
    )
    sp_status.add_argument(
        "--workspace-dir",
        "--workspace",
        dest="workspace_dir",
        default=".",
        help="Workspace root directory (default: .)",
    )
    sp_status.add_argument("--ticker", required=True, help="Issuer ticker symbol")
    sp_status.add_argument(
        "--model",
        default=None,
        help="Path to model .xlsx workbook (default: current version from data/models.json)",
    )
    sp_status.add_argument("--fingerprint", default=None, help="Path to model fingerprint JSON")
    sp_status.add_argument(
        "--mapping",
        default=None,
        help="Path to mapping.json (default: <workspace-dir>/data/actuals/<TICKER>/mapping.json)",
    )
    sp_status.set_defaults(func=_cmd_status)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
