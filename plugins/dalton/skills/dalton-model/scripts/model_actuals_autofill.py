#!/usr/bin/env python3
"""Structured actuals autofill CLI for financial modeling (P2).

Step 2 implements the ``snapshot`` subcommand: normalizes raw disclosure files
stored in the workspace (structured XBRL JSON exports and press-release / filing
tables in Markdown pipe-table or HTML ``<table>`` format) into a unified
deterministic snapshot at ``data/actuals/<TICKER>/<PERIOD>.snapshot.json``.

Future steps will add ``map``, ``plan``, ``verify``, and ``status`` subcommands
on this CLI.

Standalone standard-library script: reads workspace files only, contains no
deployment-profile or capability checks, and makes no network calls.
"""

from __future__ import annotations

import argparse
from datetime import date, timedelta
from html.parser import HTMLParser
import json
import math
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
            facts.append(
                {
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
            )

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
    if any(
        k in low
        for k in ("non-gaap", "reconciliation", "adjusted ebitda", "free cash flow", "adjusted ebita", "非公认会计准则")
    ):
        return "non_gaap"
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

    for idx_in_list, cand in enumerate(candidates):
        t_idx = cand["table_idx"]
        title = _table_title_from_context(cand["context_lines"], t_idx)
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
        for pos, (t_idx, tbl, grid) in enumerate(valid_html_tables):
            title = _table_title_from_context(tbl["context"], t_idx)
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


# ---------------------------------------------------------------------------
# CLI entry point (subcommand structure ready for map / plan / verify / status)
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
    # Future subcommands (map, plan, verify, status) will be registered here in steps 3-4.
    sp_snap = subparsers.add_parser(
        "snapshot",
        help="Normalize local disclosure files into data/actuals/<TICKER>/<PERIOD>.snapshot.json",
    )
    sp_snap.add_argument("--workspace-dir", default=".", help="Workspace root directory (default: .)")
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

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
