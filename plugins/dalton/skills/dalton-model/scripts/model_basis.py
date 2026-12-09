#!/usr/bin/env python3
"""Model currency/unit-scale declaration store and basis resolver (modeling P2 §3.2–§3.3).

Declaration storage:
    <workspace_dir>/data/model_line_mapping_<TICKER>.json
    Top-level key ``model_basis``:
        {
          "fiscal_year_end_month": 12,
          "percent_storage": "fraction",
          "sheets": {
            "<sheet>": {
              "currency": "USD",
              "unit_scale": 1000000,
              "status": "confirmed",
              "confirmed_by": "declared",
              "evidence": "..."
            }
          }
        }
    All other top-level fields (such as ``rows``) are preserved verbatim.

Usage:
    python3 model_basis.py show --ticker <TICKER> [--workspace <DIR>] [--model <model.xlsx> | --fingerprint <fp.json>] [--sheet <SHEET>] [--json]
    python3 model_basis.py declare --ticker <TICKER> --sheet <SHEET> --currency <CCY> --unit-scale <SCALE> [--workspace <DIR>] [--percent-storage <MODE>] [--fiscal-year-end-month <1-12>] [--evidence <TEXT>]

Pure Python standard library at import time (no third-party dependencies).
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any

_CCY_PREFIX = r"(?:(?<![A-Za-z])(?:rmb|cny|usd|hkd|eur|jpy|gbp|twd|sgd|aud|cad|krw|chf|inr|us\s*\$|hk\s*\$|nt\s*\$)|[$¥€£])"

_BILLION_RE = re.compile(
    rf"(?:\b(?:billions?|bn)\b|{_CCY_PREFIX}\s*(?:bn|b)(?=$|[^A-Za-z])|\bin\s+b(?=$|[\s)\]）,;:])|(?:^|[\s(\[（【])b[)）])",
    re.IGNORECASE,
)
_MILLION_RE = re.compile(
    rf"(?:\b(?:millions?|mm|mn)\b|{_CCY_PREFIX}\s*(?:mm|mn|m)(?=$|[^A-Za-z])|\bin\s+(?:mm|mn|m)(?=$|[\s)\]）,;:])|(?:^|[\s(\[（【])(?:mm|mn|m)[)）])",
    re.IGNORECASE,
)
_THOUSAND_RE = re.compile(
    rf"(?:'000|(?<![0-9,])\b000(?:'?s)?\b|(?<![0-9,])000[)）]|\bthousands?\b|{_CCY_PREFIX}\s*k(?=$|[^A-Za-z])|\bin\s+k(?=$|[\s)\]）,;:])|(?:^|[\s(\[（【])k[)）])",
    re.IGNORECASE,
)
_STR_SCALE_LETTER_RE = re.compile(r"\b(?:k|m|mm|mn|b|bn)\b", re.IGNORECASE)
_CURRENCY_WORDS_RE = re.compile(
    r"(?<![A-Za-z])(?:rmb|cny|usd|hkd|eur|jpy|gbp|twd|sgd|aud|cad|krw|chf|inr)(?=$|[^A-Za-z])",
    re.IGNORECASE,
)

_CCY_CONCAT_LOOKAHEAD = r"(?=$|[^A-Za-z]|(?:mm|mn|bn|m|b|k)(?=$|[^A-Za-z]))"
_CCY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(rf"(?<![A-Za-z])(?:RMB|CNY){_CCY_CONCAT_LOOKAHEAD}|人民币", re.IGNORECASE), "CNY"),
    (re.compile(rf"(?<![A-Za-z])HKD{_CCY_CONCAT_LOOKAHEAD}|(?<![A-Za-z])HK\s*\$|港元|港币", re.IGNORECASE), "HKD"),
    (re.compile(rf"(?<![A-Za-z])EUR{_CCY_CONCAT_LOOKAHEAD}|€|欧元", re.IGNORECASE), "EUR"),
    (re.compile(rf"(?<![A-Za-z])GBP{_CCY_CONCAT_LOOKAHEAD}|£|英镑", re.IGNORECASE), "GBP"),
    (re.compile(rf"(?<![A-Za-z])JPY{_CCY_CONCAT_LOOKAHEAD}|日元", re.IGNORECASE), "JPY"),
    (re.compile(rf"(?<![A-Za-z])TWD{_CCY_CONCAT_LOOKAHEAD}|(?<![A-Za-z])NT\s*\$|新台币|台币", re.IGNORECASE), "TWD"),
    (re.compile(rf"(?<![A-Za-z])SGD{_CCY_CONCAT_LOOKAHEAD}|(?<![A-Za-z])S\$|新加坡元|新元", re.IGNORECASE), "SGD"),
    (re.compile(rf"(?<![A-Za-z])AUD{_CCY_CONCAT_LOOKAHEAD}|(?<![A-Za-z])A\$|澳元", re.IGNORECASE), "AUD"),
    (re.compile(rf"(?<![A-Za-z])CAD{_CCY_CONCAT_LOOKAHEAD}|(?<![A-Za-z])C\$|加元", re.IGNORECASE), "CAD"),
    (re.compile(rf"(?<![A-Za-z])KRW{_CCY_CONCAT_LOOKAHEAD}|₩|韩元", re.IGNORECASE), "KRW"),
    (re.compile(rf"(?<![A-Za-z])CHF{_CCY_CONCAT_LOOKAHEAD}|瑞郎", re.IGNORECASE), "CHF"),
    (re.compile(rf"(?<![A-Za-z])INR{_CCY_CONCAT_LOOKAHEAD}|₹|卢比", re.IGNORECASE), "INR"),
    (re.compile(rf"(?<![A-Za-z])USD{_CCY_CONCAT_LOOKAHEAD}|(?<![A-Za-z])US\s*\$|美元|\$", re.IGNORECASE), "USD"),
    (re.compile(r"¥|元"), "CNY"),
)
_ISO3_RE = re.compile(r"^[A-Za-z]{3}$")
VALID_PERCENT_STORAGE: frozenset[str] = frozenset({"fraction", "points"})


def normalize_percent_storage(raw: Any) -> str | None:
    """Normalize percent_storage to ``'fraction'`` or ``'points'`` (legacy ``'decimal'`` maps to ``'fraction'``)."""
    if not isinstance(raw, str):
        return None
    low = raw.strip().lower()
    if not low:
        return None
    if low in ("fraction", "decimal"):
        return "fraction"
    if low == "points":
        return "points"
    return None


def normalize_currency(raw: Any, *, allow_unknown_iso3: bool = False) -> str | None:
    """Normalize currency aliases/header text to canonical 3-letter codes (e.g. RMB/人民币 -> CNY, US$/美元 -> USD)."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    for rx, code in _CCY_PATTERNS:
        if rx.search(s):
            return code
    if allow_unknown_iso3 and _ISO3_RE.fullmatch(s):
        return s.upper()
    return None


def parse_currency(text: Any) -> str | None:
    """Parse explicit reporting currency code from header/unit text, or None if absent."""
    return normalize_currency(text, allow_unknown_iso3=False)


def parse_unit_scale(
    raw_scale: Any = None,
    raw_unit_text: Any = None,
) -> tuple[float | None, bool]:
    """Shared monetary unit scale parser for both model and consensus sides -> ``(scale_or_none, was_explicit)``."""
    if raw_scale is not None and raw_scale != "":
        if isinstance(raw_scale, (int, float)) and not isinstance(raw_scale, bool):
            val = float(raw_scale)
            return (val, True) if math.isfinite(val) and val > 0 else (None, True)
        s = str(raw_scale).strip()
        try:
            val = float(s)
            return (val, True) if math.isfinite(val) and val > 0 else (None, True)
        except ValueError:
            raw_unit_text = s

    if raw_unit_text is None:
        return None, False
    txt = str(raw_unit_text).strip()
    if not txt:
        return None, False
    low = txt.lower().strip("()[]（）【】 ")
    if "千亿" in low:
        return 1e11, True
    if "百亿" in low:
        return 1e10, True
    if "十亿" in low or _BILLION_RE.search(txt) or low in ("bn", "b"):
        return 1e9, True
    if "亿" in low:
        return 1e8, True
    if "千万" in low:
        return 1e7, True
    if "百万" in low or _MILLION_RE.search(txt) or low in ("mm", "mn", "m"):
        return 1e6, True
    if "万" in low:
        return 1e4, True
    if "千" in low or _THOUSAND_RE.search(txt) or low in ("k", "000"):
        return 1e3, True
    if low in (
        "1",
        "raw",
        "unit",
        "units",
        "actual",
        "exact",
        "元",
        "人民币元",
        "美元",
        "港元",
        "港币",
        "rmb",
        "cny",
        "usd",
        "hkd",
        "eur",
        "gbp",
        "jpy",
        "$",
        "¥",
        "€",
        "£",
    ):
        return 1.0, True
    if parse_currency(txt) is not None:
        stripped = _CURRENCY_WORDS_RE.sub(" ", low)
        if not any(tok in stripped for tok in ("万", "亿", "千", "百")) and not _STR_SCALE_LETTER_RE.search(stripped):
            return 1.0, True
    return None, True


def _scales_equal(a: float, b: float) -> bool:
    if a <= 0 or b <= 0:
        return False
    return abs(a - b) <= 1e-9 * max(abs(a), abs(b))


def _clean_scale(val: float | int | None) -> int | float | None:
    if val is None:
        return None
    f = float(val)
    if not math.isfinite(f) or f <= 0:
        return None
    return int(f) if f.is_integer() else f


def _fmt_scale(val: float | int | None) -> str:
    cleaned = _clean_scale(val)
    if cleaned is None:
        return "未知"
    if isinstance(cleaned, int):
        return str(cleaned)
    return f"{cleaned:g}"


def format_basis_unit_label(currency: str | None, unit_scale: float | int | None) -> str | None:
    """Format a compact display unit label from currency and numeric scale (e.g. ``USD MM``)."""
    sc = _clean_scale(unit_scale)
    ccy = normalize_currency(currency, allow_unknown_iso3=True) or str(currency or "").strip().upper()
    scale_names: dict[int, str] = {
        1: "",
        1_000: "'000",
        10_000: "万",
        1_000_000: "MM",
        100_000_000: "亿",
        1_000_000_000: "Bn",
    }
    if sc is None:
        return ccy or None
    if isinstance(sc, int) and sc in scale_names:
        suffix = scale_names[sc]
        if ccy and suffix:
            return f"{ccy} {suffix}"
        if ccy:
            return ccy
        return suffix or "1"
    return f"{ccy} ({_fmt_scale(sc)})".strip() if ccy else _fmt_scale(sc)


def mapping_file_path(workspace_dir: str | Path, ticker: str) -> Path:
    """Return ``<workspace_dir>/data/model_line_mapping_<TICKER>.json``."""
    tk = str(ticker or "").strip().upper()
    if not tk:
        raise ValueError("ticker must be non-empty")
    return Path(workspace_dir).expanduser().resolve() / "data" / f"model_line_mapping_{tk}.json"


def _load_mapping_doc(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _load_mapping_doc_strict(path: Path) -> dict[str, Any]:
    """Load existing mapping JSON strictly; never silently ignore read or parse errors."""
    if not path.exists():
        return {}
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"无法读取映射文件 {path}（{exc}），原文件未修改，请修复后再运行 declare") from exc
    try:
        parsed = json.loads(raw_text)
    except ValueError as exc:
        raise ValueError(f"映射文件 {path} JSON 解析失败（{exc}），原文件未修改，请修复该文件后再运行 declare") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"映射文件 {path} 顶层必须是 JSON 对象，原文件未修改，请修复该文件后再运行 declare")
    return parsed


def _find_sheet_entry(sheets_map: dict[str, Any], sheet: str | None) -> tuple[str | None, dict[str, Any] | None]:
    if not sheet or not isinstance(sheets_map, dict):
        return None, None
    exact = sheets_map.get(sheet)
    if isinstance(exact, dict):
        return sheet, exact
    target_low = str(sheet).strip().lower()
    for k, v in sheets_map.items():
        if str(k).strip().lower() == target_low and isinstance(v, dict):
            return str(k), v
    return None, None


def _select_target_model_sheet(fingerprint: dict[str, Any] | None, ticker: str | None) -> str | None:
    if not isinstance(fingerprint, dict):
        return None
    tk = str(ticker or "").strip().upper()
    entries = fingerprint.get("sheet_order") or []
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
    sheets = fingerprint.get("sheets") or {}
    if isinstance(sheets, dict):
        for sname in sheets:
            if str(sname).lower().startswith("model"):
                return str(sname)
        for sname in sheets:
            return str(sname)
    return None


def resolve_model_basis(
    workspace_dir: str | Path | None,
    ticker: str | None,
    sheet: str | None,
    fingerprint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve model reporting basis for ``sheet`` following P2 §3.3 precedence.

    Order:
    1. Confirmed declaration in ``<workspace_dir>/data/model_line_mapping_<TICKER>.json`` -> ``model_basis``
    2. Header unit text in ``fingerprint["sheets"][sheet]["period_axis"]``
    3. Unknown

    If declared currency, unit_scale, or fiscal_year_end_month disagrees with explicit header metadata,
    returns ``status="conflict"`` with both sides described in ``detail``.
    """
    eff_sheet = sheet or _select_target_model_sheet(fingerprint, ticker)

    # 1. Read workspace declaration (if present)
    mpath: Path | None = None
    if workspace_dir is not None and ticker and str(ticker).strip():
        try:
            mpath = mapping_file_path(workspace_dir, str(ticker))
        except ValueError:
            mpath = None
    doc = _load_mapping_doc(mpath)
    mb_raw = doc.get("model_basis") if isinstance(doc.get("model_basis"), dict) else {}
    decl_fy_raw = mb_raw.get("fiscal_year_end_month")
    decl_fy: int | None = (
        int(decl_fy_raw)
        if isinstance(decl_fy_raw, int) and not isinstance(decl_fy_raw, bool) and 1 <= int(decl_fy_raw) <= 12
        else None
    )
    decl_pct = normalize_percent_storage(mb_raw.get("percent_storage"))

    sheets_decl = mb_raw.get("sheets") if isinstance(mb_raw.get("sheets"), dict) else {}
    _, sheet_decl = _find_sheet_entry(sheets_decl, eff_sheet)
    decl_confirmed = isinstance(sheet_decl, dict) and str(sheet_decl.get("status") or "").strip().lower() == "confirmed"
    decl_currency: str | None = None
    decl_scale: int | float | None = None
    decl_evidence: str | None = None
    if decl_confirmed and sheet_decl is not None:
        decl_currency = normalize_currency(sheet_decl.get("currency"), allow_unknown_iso3=True)
        parsed_ds, _ = parse_unit_scale(sheet_decl.get("unit_scale"), None)
        decl_scale = _clean_scale(parsed_ds)
        ev_raw = sheet_decl.get("evidence")
        if isinstance(ev_raw, str) and ev_raw.strip():
            decl_evidence = ev_raw.strip()
        elif isinstance(ev_raw, list) and ev_raw:
            ev_bits: list[str] = []
            for item in ev_raw[:2]:
                if isinstance(item, dict):
                    lbl_e = str(item.get("label") or item.get("cell") or "").strip()
                    per_e = str(item.get("period") or "").strip()
                    mv_e = item.get("model_value")
                    dv_e = item.get("disclosed_value")
                    if lbl_e and per_e:
                        ev_bits.append(f"{lbl_e} {per_e}: {mv_e} vs {dv_e}")
            if ev_bits:
                decl_evidence = "; ".join(ev_bits)
        if decl_currency is None and decl_scale is None:
            decl_confirmed = False

    # 2. Read header unit text and explicit fiscal year end from fingerprint
    sh_data = (
        (fingerprint.get("sheets") or {}).get(eff_sheet)
        if (isinstance(fingerprint, dict) and eff_sheet and isinstance(fingerprint.get("sheets"), dict))
        else None
    )
    p_axis = sh_data.get("period_axis") if isinstance(sh_data, dict) and isinstance(sh_data.get("period_axis"), dict) else {}
    hdr_unit_text_raw = p_axis.get("unit_text")
    hdr_unit_text: str | None = (
        str(hdr_unit_text_raw).strip() if isinstance(hdr_unit_text_raw, str) and hdr_unit_text_raw.strip() else None
    )
    hdr_unit_cell = p_axis.get("unit_text_cell")

    hdr_scale_raw = p_axis.get("unit_scale_parsed")
    if hdr_scale_raw is not None:
        hdr_scale = _clean_scale(hdr_scale_raw)
    elif hdr_unit_text:
        parsed_hs, _ = parse_unit_scale(None, hdr_unit_text)
        hdr_scale = _clean_scale(parsed_hs)
    else:
        hdr_scale = None
    hdr_currency = parse_currency(hdr_unit_text) or normalize_currency(
        p_axis.get("header_currency"), allow_unknown_iso3=False
    )

    hdr_fy_raw = p_axis.get("fiscal_year_end_month")
    hdr_fy: int | None = (
        int(hdr_fy_raw)
        if isinstance(hdr_fy_raw, int) and not isinstance(hdr_fy_raw, bool) and 1 <= int(hdr_fy_raw) <= 12
        else None
    )
    hdr_fy_explicit = bool(p_axis.get("fiscal_year_end_explicit")) and hdr_fy is not None

    fy_conflict = decl_fy is not None and hdr_fy_explicit and hdr_fy is not None and decl_fy != hdr_fy
    fy_end_month: int | None = None if fy_conflict else (decl_fy if decl_fy is not None else (hdr_fy if hdr_fy is not None else 12))
    percent_storage = decl_pct

    # 3. Combine according to §3.3 rules
    scale_conflict = (
        decl_confirmed
        and decl_scale is not None
        and hdr_scale is not None
        and not _scales_equal(float(decl_scale), float(hdr_scale))
    )
    ccy_conflict = (
        decl_confirmed
        and decl_currency is not None
        and hdr_currency is not None
        and decl_currency != hdr_currency
    )
    if scale_conflict or ccy_conflict or fy_conflict:
        conflict_parts: list[str] = []
        if scale_conflict or ccy_conflict:
            decl_desc = f"{decl_currency or '未写币种'} / {_fmt_scale(decl_scale)}"
            hdr_loc = f"{hdr_unit_cell}=" if hdr_unit_cell else ""
            hdr_desc = f"{hdr_currency or '未写币种'} / {_fmt_scale(hdr_scale)}"
            conflict_parts.append(
                f"单位声明为 {decl_desc}，表头（{hdr_loc}{hdr_unit_text!r}）为 {hdr_desc}"
            )
        if fy_conflict:
            conflict_parts.append(
                f"财年截止月声明为 {decl_fy} 月，表头明确为 {hdr_fy} 月"
            )
        detail = f"声明与表头冲突（工作表 {eff_sheet or '-'}）：" + "；".join(conflict_parts)
        return {
            "currency": None,
            "unit_scale": None,
            "percent_storage": percent_storage,
            "fiscal_year_end_month": fy_end_month,
            "status": "conflict",
            "detail": detail,
        }

    if decl_confirmed:
        resolved_ccy = decl_currency or hdr_currency
        resolved_scale = decl_scale if decl_scale is not None else hdr_scale
        ev_suffix = f"；证据：{decl_evidence}" if decl_evidence else ""
        detail = (
            f"已确认声明（工作表 {eff_sheet or '-'}："
            f"{resolved_ccy or '未写币种'} / {_fmt_scale(resolved_scale)}{ev_suffix}）"
        )
        return {
            "currency": resolved_ccy,
            "unit_scale": resolved_scale,
            "percent_storage": percent_storage,
            "fiscal_year_end_month": fy_end_month,
            "status": "declared",
            "detail": detail,
        }

    if hdr_scale is not None:
        hdr_loc = f"{hdr_unit_cell}=" if hdr_unit_cell else ""
        detail = (
            f"表头文字（{hdr_loc}{hdr_unit_text!r}）："
            f"{hdr_currency or '币种未明'} / {_fmt_scale(hdr_scale)}"
        )
        return {
            "currency": hdr_currency,
            "unit_scale": hdr_scale,
            "percent_storage": percent_storage,
            "fiscal_year_end_month": fy_end_month,
            "status": "header",
            "detail": detail,
        }

    if hdr_unit_text:
        detail = f"表头文字 {hdr_unit_text!r} 无法解析量级，且工作区尚无已确认的 model_basis 声明"
    else:
        detail = "表头前 4 行前 10 列未找到可解析的单位文字，且工作区尚无已确认的 model_basis 声明"
    return {
        "currency": hdr_currency,
        "unit_scale": None,
        "percent_storage": percent_storage,
        "fiscal_year_end_month": fy_end_month,
        "status": "unknown",
        "detail": detail,
    }


def declare_model_basis(
    *,
    workspace_dir: str | Path,
    ticker: str,
    sheet: str,
    currency: str,
    unit_scale: float | int | str,
    percent_storage: str | None = None,
    fiscal_year_end_month: int | None = None,
    evidence: str | None = None,
) -> dict[str, Any]:
    """Persist a confirmed ``model_basis`` sheet declaration into ``data/model_line_mapping_<TICKER>.json``."""
    tk = str(ticker or "").strip().upper()
    if not tk:
        raise ValueError("ticker must be non-empty")
    sh = str(sheet or "").strip()
    if not sh:
        raise ValueError("sheet must be non-empty")
    ccy = normalize_currency(currency, allow_unknown_iso3=True)
    if not ccy:
        raise ValueError(f"invalid currency: {currency!r}")
    parsed_scale, _ = parse_unit_scale(unit_scale, None)
    cleaned_scale = _clean_scale(parsed_scale)
    if cleaned_scale is None:
        raise ValueError(f"invalid unit_scale: {unit_scale!r}")
    if fiscal_year_end_month is not None:
        if isinstance(fiscal_year_end_month, bool) or not (1 <= int(fiscal_year_end_month) <= 12):
            raise ValueError(f"fiscal_year_end_month must be 1..12, got {fiscal_year_end_month!r}")

    mpath = mapping_file_path(workspace_dir, tk)
    doc = _load_mapping_doc_strict(mpath)
    mb = doc.get("model_basis")
    if not isinstance(mb, dict):
        mb = {}
        doc["model_basis"] = mb
    if fiscal_year_end_month is not None:
        mb["fiscal_year_end_month"] = int(fiscal_year_end_month)
    if percent_storage is not None and str(percent_storage).strip():
        norm_pct = normalize_percent_storage(percent_storage)
        if norm_pct is None:
            raise ValueError(
                f"invalid percent_storage: {percent_storage!r} (expected 'fraction' or 'points')"
            )
        mb["percent_storage"] = norm_pct

    sheets = mb.get("sheets")
    if not isinstance(sheets, dict):
        sheets = {}
        mb["sheets"] = sheets

    existing_key, prev_entry_raw = _find_sheet_entry(sheets, sh)
    target_key = existing_key if existing_key is not None else sh
    prev_entry = prev_entry_raw if isinstance(prev_entry_raw, dict) else {}
    ev_str = str(evidence).strip() if isinstance(evidence, str) and evidence.strip() else prev_entry.get("evidence")
    sheet_entry: dict[str, Any] = {
        "currency": ccy,
        "unit_scale": cleaned_scale,
        "status": "confirmed",
        "confirmed_by": "declared",
        "evidence": ev_str or "",
    }
    if fiscal_year_end_month is not None:
        sheet_entry["fiscal_year_end_month"] = int(fiscal_year_end_month)
    elif (
        isinstance(prev_entry.get("fiscal_year_end_month"), int)
        and not isinstance(prev_entry.get("fiscal_year_end_month"), bool)
        and str(prev_entry.get("confirmed_by") or "").strip().lower() != "value_match"
    ):
        sheet_entry["fiscal_year_end_month"] = int(prev_entry["fiscal_year_end_month"])
    sheets[target_key] = sheet_entry

    mpath.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = mpath.with_name(f".{mpath.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp_path, mpath)

    return {
        "status": "ok",
        "mapping_path": str(mpath),
        "ticker": tk,
        "sheet": target_key,
        "model_basis": mb,
    }


def record_inferred_model_basis(
    *,
    workspace_dir: str | Path,
    ticker: str,
    sheet: str,
    currency: str,
    unit_scale: float | int,
    evidence: list[dict[str, Any]] | str,
    fiscal_year_end_month: int | None = None,
    percent_storage: str | None = None,
    overwrite_existing: bool = False,
) -> dict[str, Any]:
    """Persist a uniquely inferred ``model_basis`` entry (``confirmed_by="value_match"``) per P2 §3.4.

    Never overwrites an already-confirmed manual/declared entry unless ``overwrite_existing=True``.
    Callers must invoke this helper ONLY when unit inference produced a unique confirmed match.
    """
    tk = str(ticker or "").strip().upper()
    if not tk:
        raise ValueError("ticker must be non-empty")
    sh = str(sheet or "").strip()
    if not sh:
        raise ValueError("sheet must be non-empty")
    ccy = normalize_currency(currency, allow_unknown_iso3=True)
    if not ccy:
        raise ValueError(f"invalid currency: {currency!r}")
    parsed_scale, _ = parse_unit_scale(unit_scale, None)
    cleaned_scale = _clean_scale(parsed_scale)
    if cleaned_scale is None:
        raise ValueError(f"invalid unit_scale: {unit_scale!r}")
    if fiscal_year_end_month is not None:
        if isinstance(fiscal_year_end_month, bool) or not (1 <= int(fiscal_year_end_month) <= 12):
            raise ValueError(f"fiscal_year_end_month must be 1..12, got {fiscal_year_end_month!r}")
    norm_pct: str | None = None
    if percent_storage is not None and str(percent_storage).strip():
        norm_pct = normalize_percent_storage(percent_storage)
        if norm_pct is None:
            raise ValueError(
                f"invalid percent_storage: {percent_storage!r} (expected 'fraction' or 'points')"
            )

    mpath = mapping_file_path(workspace_dir, tk)
    doc = _load_mapping_doc_strict(mpath)
    mb = doc.get("model_basis")
    if not isinstance(mb, dict):
        mb = {}
        doc["model_basis"] = mb
    if fiscal_year_end_month is not None and "fiscal_year_end_month" not in mb:
        mb["fiscal_year_end_month"] = int(fiscal_year_end_month)
    if norm_pct is not None and "percent_storage" not in mb:
        mb["percent_storage"] = norm_pct

    sheets = mb.get("sheets")
    if not isinstance(sheets, dict):
        sheets = {}
        mb["sheets"] = sheets

    existing_key, prev_entry_raw = _find_sheet_entry(sheets, sh)
    target_key = existing_key if existing_key is not None else sh
    prev_entry = prev_entry_raw if isinstance(prev_entry_raw, dict) else {}
    prev_status = str(prev_entry.get("status") or "").strip().lower()
    prev_by = str(prev_entry.get("confirmed_by") or "").strip().lower()
    if prev_status == "confirmed" and prev_by not in ("", "value_match") and not overwrite_existing:
        return {
            "status": "preserved",
            "mapping_path": str(mpath),
            "ticker": tk,
            "sheet": target_key,
            "model_basis": mb,
        }

    if isinstance(evidence, list):
        ev_payload: list[dict[str, Any]] | str = [item for item in evidence if isinstance(item, dict)]
    else:
        ev_payload = str(evidence or "").strip()

    sheets[target_key] = {
        "currency": ccy,
        "unit_scale": cleaned_scale,
        "status": "confirmed",
        "confirmed_by": "value_match",
        "evidence": ev_payload,
    }

    mpath.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = mpath.with_name(f".{mpath.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp_path, mpath)

    return {
        "status": "ok",
        "mapping_path": str(mpath),
        "ticker": tk,
        "sheet": target_key,
        "model_basis": mb,
    }


def _collect_sheet_evidence(fingerprint: dict[str, Any] | None, sheet: str | None) -> dict[str, Any]:
    """Extract header text and recent revenue period magnitudes for ``show``."""
    out: dict[str, Any] = {
        "header_unit_text": None,
        "header_unit_cell": None,
        "header_currency": None,
        "header_unit_scale": None,
        "revenue_row": None,
        "revenue_label": None,
        "recent_revenue": [],
    }
    if not isinstance(fingerprint, dict) or not sheet:
        return out
    sh_data = (fingerprint.get("sheets") or {}).get(sheet)
    if not isinstance(sh_data, dict):
        return out

    p_axis = sh_data.get("period_axis") or {}
    hdr_txt = p_axis.get("unit_text")
    hdr_txt_s = str(hdr_txt).strip() if isinstance(hdr_txt, str) and hdr_txt.strip() else None
    out["header_unit_text"] = hdr_txt_s
    out["header_unit_cell"] = p_axis.get("unit_text_cell")
    out["header_currency"] = parse_currency(hdr_txt_s) or normalize_currency(
        p_axis.get("header_currency"), allow_unknown_iso3=False
    )
    parsed_hs = p_axis.get("unit_scale_parsed")
    if parsed_hs is None and hdr_txt_s:
        parsed_hs, _ = parse_unit_scale(None, hdr_txt_s)
    out["header_unit_scale"] = _clean_scale(parsed_hs)

    anchors = sh_data.get("semantic_anchors") or {}
    lim = sh_data.get("line_item_map") or {}
    rev_row = anchors.get("total_revenue_row")
    if rev_row is None and isinstance(lim, dict):
        for r_s, rmeta in lim.items():
            lbl = str((rmeta or {}).get("label") or "").strip().lower()
            if lbl in ("total revenue", "revenue", "net revenue", "net revenues", "total net revenues", "总收入", "营业总收入", "营业收入"):
                try:
                    rev_row = int(r_s)
                    break
                except ValueError:
                    pass
    if rev_row is None:
        return out

    out["revenue_row"] = int(rev_row)
    out["revenue_label"] = str((lim.get(str(rev_row)) or {}).get("label") or "").strip() or None

    cols = p_axis.get("columns") or {}
    cells = sh_data.get("cells") or {}
    samples: list[dict[str, Any]] = []
    ordered_cols = sorted(
        (
            (int(cinfo.get("col_index") or 0), col_l, cinfo)
            for col_l, cinfo in cols.items()
            if isinstance(cinfo, dict) and cinfo.get("kind") in ("annual", "quarter")
        ),
        key=lambda x: x[0],
    )
    for _, col_l, cinfo in ordered_cols:
        cmeta = cells.get(f"{col_l}{rev_row}")
        if not isinstance(cmeta, dict):
            continue
        val = cmeta.get("cached_value")
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
            fval = float(val)
            mag = f"10^{math.floor(math.log10(abs(fval)))}" if abs(fval) > 0 else "0"
            samples.append(
                {
                    "period": str(cinfo.get("raw") or cinfo.get("normalized") or col_l),
                    "kind": cinfo.get("kind"),
                    "is_forecast": bool(cinfo.get("is_forecast", False)),
                    "cell": f"{col_l}{rev_row}",
                    "value": fval,
                    "magnitude": mag,
                }
            )
    actuals = [s for s in samples if not s["is_forecast"]]
    forecasts = [s for s in samples if s["is_forecast"]]
    recent = (actuals[-4:] + forecasts[:2]) if actuals else samples[-6:]
    out["recent_revenue"] = recent
    return out


def _infer_workspace_dir(explicit_workspace: str | None, model_path: str | None) -> Path:
    if explicit_workspace:
        return Path(explicit_workspace).expanduser().resolve()
    if model_path:
        mp = Path(model_path).expanduser().resolve()
        for parent in mp.parents:
            if (parent / ".agents" / "modeling-lock.json").exists():
                return parent
        if mp.parent.name == "model":
            return mp.parent.parent
        return mp.parent
    return Path.cwd().resolve()


def _load_fingerprint_for_show(
    fingerprint_path: str | None,
    model_path: str | None,
    ticker: str | None,
) -> dict[str, Any] | None:
    if fingerprint_path:
        fp_p = Path(fingerprint_path).expanduser().resolve()
        raw = json.loads(fp_p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    if model_path:
        scripts_dir = Path(__file__).resolve().parent
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        import model_fingerprint  # lazy import so model_basis stays stdlib-only

        return model_fingerprint.build_fingerprint(Path(model_path).expanduser().resolve(), ticker=ticker)
    return None


def show_model_basis(
    *,
    workspace_dir: str | Path,
    ticker: str,
    sheet: str | None = None,
    fingerprint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return resolved basis conclusion plus header and revenue-magnitude evidence."""
    ws_resolved = Path(workspace_dir).expanduser().resolve()
    tk = str(ticker or "").strip().upper()
    eff_sheet = sheet or _select_target_model_sheet(fingerprint, tk)
    basis = resolve_model_basis(ws_resolved, tk, eff_sheet, fingerprint)
    evidence = _collect_sheet_evidence(fingerprint, eff_sheet)
    mpath = mapping_file_path(ws_resolved, tk)
    return {
        "ticker": tk,
        "sheet": eff_sheet,
        "workspace_dir": str(ws_resolved),
        "mapping_path": str(mpath),
        "basis": basis,
        "evidence": evidence,
    }


def _format_show_text(payload: dict[str, Any]) -> str:
    basis = payload["basis"]
    ev = payload["evidence"]
    sheet = payload.get("sheet") or "<工作表>"
    ticker = payload.get("ticker") or "<TICKER>"
    ws_str = payload.get("workspace_dir") or "."
    fy_disp = basis["fiscal_year_end_month"] if basis["fiscal_year_end_month"] is not None else "-"
    lines = [
        f"Model Basis ({ticker} / {sheet})",
        f"  status: {basis['status']}",
        f"  currency: {basis['currency'] or '-'}",
        f"  unit_scale: {_fmt_scale(basis['unit_scale'])}",
        f"  fiscal_year_end_month: {fy_disp}",
        f"  percent_storage: {basis['percent_storage'] or '-'}",
        f"  detail: {basis['detail']}",
        f"  mapping_file: {payload['mapping_path']}",
        "Evidence:",
        f"  header_unit_text: {ev['header_unit_text']!r} (cell={ev['header_unit_cell'] or '-'}, "
        f"currency={ev['header_currency'] or '-'}, unit_scale={_fmt_scale(ev['header_unit_scale'])})",
    ]
    recent = ev.get("recent_revenue") or []
    if recent:
        rev_lbl = ev.get("revenue_label") or f"row {ev.get('revenue_row')}"
        samples_str = ", ".join(
            f"{s['period']}={s['value']:,.2f} ({s['magnitude']})" for s in recent
        )
        lines.append(f"  revenue ({rev_lbl}, row {ev['revenue_row']}): {samples_str}")
    else:
        lines.append("  revenue: (未读取到收入行数值)")
    if basis["status"] in ("unknown", "conflict"):
        lines.append(
            "Next step: "
            f'python3 model_basis.py declare --workspace "{ws_str}" --ticker {ticker} --sheet "{sheet}" '
            "--currency <CCY> --unit-scale <SCALE>"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect or declare model currency and unit scale.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_show = sub.add_parser("show", help="Show resolved model basis and supporting evidence")
    p_show.add_argument("--workspace", "--workspace-dir", dest="workspace", default=None)
    p_show.add_argument("--ticker", required=True)
    p_show.add_argument("--sheet", default=None)
    p_show.add_argument("--fingerprint", default=None, help="Path to fingerprint JSON (stdlib-only)")
    p_show.add_argument("--model", default=None, help="Path to model .xlsx workbook")
    p_show.add_argument("--json", dest="as_json", action="store_true", help="Output JSON instead of text")

    p_decl = sub.add_parser("declare", help="Write confirmed sheet currency and unit_scale declaration")
    p_decl.add_argument("--workspace", "--workspace-dir", dest="workspace", default=None)
    p_decl.add_argument("--model", default=None, help="Optional model path used to infer workspace when --workspace is omitted")
    p_decl.add_argument("--ticker", required=True)
    p_decl.add_argument("--sheet", required=True)
    p_decl.add_argument("--currency", required=True)
    p_decl.add_argument("--unit-scale", dest="unit_scale", required=True)
    p_decl.add_argument(
        "--percent-storage",
        dest="percent_storage",
        default=None,
        help="Percent storage convention: fraction (default) or points",
    )
    p_decl.add_argument("--fiscal-year-end-month", dest="fiscal_year_end_month", type=int, default=None)
    p_decl.add_argument("--evidence", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "show":
        ws_dir = _infer_workspace_dir(args.workspace, args.model)
        fp = _load_fingerprint_for_show(args.fingerprint, args.model, args.ticker)
        payload = show_model_basis(
            workspace_dir=ws_dir,
            ticker=args.ticker,
            sheet=args.sheet,
            fingerprint=fp,
        )
        if args.as_json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(_format_show_text(payload))
        return 0

    if args.cmd == "declare":
        ws_dir = _infer_workspace_dir(args.workspace, args.model)
        try:
            res = declare_model_basis(
                workspace_dir=ws_dir,
                ticker=args.ticker,
                sheet=args.sheet,
                currency=args.currency,
                unit_scale=args.unit_scale,
                percent_storage=args.percent_storage,
                fiscal_year_end_month=args.fiscal_year_end_month,
                evidence=args.evidence,
            )
        except ValueError as exc:
            print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 1
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
