"""Deterministic extraction of financial figures from Markdown prose and tables (PK.9)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import posixpath
import re
from typing import Any

# Period tokens: FY2026, FY26, FY26Q3, 3Q26, 3QFY26, Q3 2026, 2026Q3, 1H26, 9M26, 2026年前三季度, LTM, NTM
_PERIOD_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])("
    r"(?:"
    r"FY(?:(?:19|20)\d{2}|[12]\d)\s*(?:Q[1-4]|[1-4]Q|H[12]|[12]H)[AEFP]?|"
    r"(?:[1-4]Q|Q[1-4]|[12]H)\s*FY(?:(?:19|20)\d{2}|[12]\d)[AEFP]?|"
    r"FY(?:(?:19|20)\d{2}|[12]\d)[AEFP]?|[1-4]Q(?:(?:19|20)\d{2}|[12]\d)[AEFP]?|(?:20\d{2}|2\d)\s*Q[1-4][AEFP]?|"
    r"Q[1-4](?:\s*['’]\s*(?:(?:19|20)\d{2}|[12]\d)|\s+(?:20\d{2}|2\d)(?!\s*[-\d.%％bp倍万亿美港元QqKk]))[AEFP]?|"
    r"[12]H(?:(?:19|20)\d{2}|[12]\d)[AEFP]?|(?:20\d{2}|2\d)\s*H[12][AEFP]?|9M(?:(?:19|20)\d{2}|[12]\d)[AEFP]?|"
    r"(?:19|20)\d{2}\s*年?\s*(?:Q[1-4]|[1-4]Q|第?[一二三四1-4]季度|前三季度|前九个月|前9个月|上半年|下半年|全年|财年|年末|年底)|"
    r"fiscal(?:\s+year)?\s+(?:19|20)\d{2}|前三季度|LTM(?:-\d{4}-\d{2})?|NTM|20\d{2}[AEFP]"
    r")(?![A-Za-z0-9])|"
    r"(?<![-–~至/])(?:19|20)\d{2}\s*年(?!\s*(?:(?:1[0-2]|0?[1-9])(?:\s*[-–~至到]\s*(?:1[0-2]|0?[1-9]))?\s*月|[一二三四五六七八九十]{1,2}\s*月|[0-3]?\d\s*[日号]|第?[一二三四1-4]\s*季|季报|中报|[上下]?半年|Q[1-4]|[1-4]Q|H[12]|[12]H|9M|前[一二三四五六七八九十\d]+\s*(?:个?月|季)|[-–~至到/]\s*(?:19|20)?\d{2}))"
    r")",
    re.IGNORECASE,
)
_LTM_EXPR_RE = re.compile(r"(?:(?<![A-Za-z0-9])(?:LTM|TTM)(?![A-Za-z0-9])|(?:过去|近)\s*12\s*个月)", re.IGNORECASE)

# Explicit structural non-data tokens to mask before numeric scanning
_SEC_ACCESSION_RE = re.compile(r"\b\d{10}-\d{2}-\d{6}\b")
_HYPHEN_DOC_CODE_RE = re.compile(r"\b(?=[A-Za-z0-9-]*[A-Za-z])[A-Za-z0-9]+(?:-[A-Za-z0-9]+){2,}\b|\b[A-Za-z]{2,}-\d{2,}-\d+\b")
_EXHIBIT_ITEM_RE = re.compile(r"\b(?:EX-\d+(?:\.\d+)?|Exhibit\s+\d+(?:\.\d+)?|Item\s+\d+(?:\.\d+)?|Form\s+\d+[A-Z-]*|Note\s+\d+(?:\.\d+)?)\b|附注\s*\d+(?:\.\d+)?", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b(?:19|20)\d{2}[-/.](?:0?[1-9]|1[0-2])(?:[-/.](?:0?[1-9]|[12]\d|3[01]))?\b")
_CN_DATE_RE = re.compile(r"(?:(?:19|20)\d{2}\s*年(?:\s*(?:1[0-2]|0?[1-9])\s*月(?:\s*(?:[0-3]?\d)(?:\s*[-–~至到]\s*(?:[0-3]?\d))?\s*[日号])?)?|(?<!\d)(?:1[0-2]|0?[1-9])\s*月(?:\s*(?:[0-3]?\d)(?:\s*[-–~至到]\s*(?:[0-3]?\d))?\s*[日号])?)")
_EN_DATE_RE = re.compile(r"\b(?:(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+(?:(?:[12]\d|3[01]|0?[1-9])(?:st|nd|rd|th)?(?:,\s*(?:19|20)\d{2})?|(?:19|20)\d{2})(?!\s*(?:[%％]|bps|bp|pct|bn|mn|billion|million|美元|港元|亿元|万元|百万元|元|倍|x\b))|(?:[12]\d|3[01]|0?[1-9])\s+(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+(?:19|20)\d{2})\b", re.IGNORECASE)
_CONTEXT_SHORT_DATE_RE = re.compile(r"(?:(?:截至|于|日期\s*[：:]?|\bas\s+of\b|\bon\b)\s*(?:0?[1-9]|1[0-2])[-/](?:0?[1-9]|[12]\d|3[01])(?:/\d{2,4})?(?!\s*(?:\d|[%％]|bps|bp|pct|bn|mn|亿|万|美元|港元|港币|元|倍|nm\b|纳米))|(?<!\d)(?:0?[1-9]|1[0-2])/(?:0?[1-9]|[12]\d|3[01])(?=\s+(?:[01]?\d|2[0-3]):[0-5]\d)|\b(?:msg|message|id|accession)\s+#?\d{12,}\b)", re.IGNORECASE)
_CLOCK_TIME_RE = re.compile(r"\b(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?\b")
_CALL_TIME_RE = re.compile(r"(?:\b(?:[01]?\d|2[0-3])(?::[0-5]\d(?::[0-5]\d)?)?\s*(?:AM|PM|a\.m\.|p\.m\.)(?:\s*(?:ET|EST|EDT|PT|PST|PDT|CT|CST|CDT|HKT|BJT|UTC|GMT))?\b|(?:北京时间|美东时间|美西时间|香港时间|纽约时间|伦敦时间|上午|下午|晚上|凌晨|早间|晚间)\s*(?:[01]?\d|2[0-3])(?::[0-5]\d|\s*[点时](?:\s*(?:[0-5]?\d\s*分|半))?)|(?<![.\d])(?:[01]?\d|2[0-3])\s*[点时]\s*(?:[0-5]?\d\s*分|半)|\b(?:UTC|GMT)\s*[+\-]\s*\d{1,2}(?::\d{2})?\b)", re.IGNORECASE)
_BATCH_CODE_RE = re.compile(r"\b\d{8}-\d{4}\b")
_YEAR_RANGE_RE = re.compile(r"(?<![A-Za-z0-9])(?:(?:19|20)\d{2}[AEFP]?\s*[-–~至/]\s*(?:(?:19|20)?\d{2})[AEFP]?|FY(?:(?:19|20)\d{2}|[12]\d)[AEFP]?\s*[-–~至/]\s*(?:FY)?(?:(?:19|20)\d{2}|[12]\d)[AEFP]?)(?![A-Za-z0-9])", re.IGNORECASE)
_STANDALONE_QUARTER_RE = re.compile(r"(?<![A-Za-z0-9$¥￥])(?:Q[1-4]|[1-4]Q|[12]H|H[12]|9M(?!\s*(?:美元|港元|元|USD|CNY|HKD)))(?![A-Za-z0-9])", re.IGNORECASE)
_STANDALONE_YEAR_RE = re.compile(r"^(?:19|20)\d{2}$")
_FILING_FORM_RE = re.compile(r"\b(?:10-K|10-Q|8-K|6-K|20-F|DEF\s*14A|S-1|13F)\b", re.IGNORECASE)
_TICKER_CODE_RE = re.compile(r"\b\d{4,6}\.(?:HK|SH|SZ|SS|BJ|TW|TWO|T|KS|KQ|SI|KL|AX|L|TO)\b|\b(?:HK|SH|SZ|SS|BJ|TW|TWO):\d{4,6}\b", re.IGNORECASE)
_ENTITY_ID_RE = re.compile(r"\b(?:P\d+|D\d+|K\d+(?:\.\d+)?|Q-\d{3}|V-\d{3}|T\d+|L-\d{3}|G-\d{3,4}|W\d+|C\d+|H\d+|v\d+|E-\d{8}-\d{2,3}|E\d{3,6}|VD-\d{8}-\d{2,3}|F-\d{3})\b")
_CITATION_RANGE_RE = re.compile(r"\[(?:回报)?引用\s*\d+(?:\s*[,，、\-–~]\s*(?:(?:回报)?引用\s*)?\d+)*\]|(?:回报)?引用\s*\d+")
_SECTION_REF_RE = re.compile(r"(?:第\s*\d+(?:\.\d+)*\s*(?:章|节|部分|篇|条|款|项|幕|讲|步|阶段|版|次|页|行|列|季度)|(?:章节|表|图表|图|附录)\s*\d+(?:\.\d+)*|\b(?:Section|Sec\.|Chapter|Ch\.|Part|Table|Figure|Fig\.|Appendix|Exhibit)\s+[A-Z]?\d+(?:\.\d+)*\b|(?<![\d.])\d+\.\d+\.\d+(?![\d.]))", re.IGNORECASE)
_FOOTNOTE_DEF_RE = re.compile(r"^\s*\[\^([^\]]+)\]:\s*(.+?)\s*$")
_FOOTNOTE_REF_RE = re.compile(r"\[\^([^\]]+)\]")
_CITATION_DEF_RE = re.compile(r"^\s*(?:[-*]\s*)?\[((?:回报)?引用\d+)\]:\s*(.+?)\s*$")
_CITATION_REF_RE = re.compile(r"\[((?:回报)?引用\d+)\]")
_ANY_FOOTNOTE_REF_RE = re.compile(r"\[\^([^\]]+)\]|\[((?:回报)?引用\d+)\]")
_KNOWN_SOURCE_PREFIXES = ("f:", "evidence:", "model:", "prov:")
_MARKDOWN_LINK_RE = re.compile(r"\[[^\]]*\]\([^)]+\)")
_INLINE_CODE_RE = re.compile(r"`[^`]+`")
_HEADING_LEVEL_RE = re.compile(r"^\s*(#{1,6})\s+")
_HEADING_PREFIX_RE = re.compile(r"^\s*#{1,6}\s+(?:(?![1-4]Q\d|[12]H\d|20\d{2}\s*[QH][1-4])\d+(?:\.\d+)*(?:[.)]\s*|\s+))?", re.IGNORECASE)
_LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)]|（\d+）|\(\d+\))\s+")
_STRUCTURAL_COUNT_RE = re.compile(r"(?:第\s*\d+\s*(?:季度|节|章|步|阶段|部分|页|行|列|条|项|版|次)|\b\d+\s*(?:个支柱|条支柱|条分歧|个分歧|个问题|条问题|个驱动|条经验|家公司|个工作区|页|行))")

# Core financial number regex (literal sign/parens, tight currency, number, scale, unit)
_NUMBER_RE = re.compile(
    r"(?P<full>"
    r"(?P<open_paren>\()?(?P<sign>[+\-−])?\s*"
    r"(?:(?P<currency>(?<![A-Za-z])(?:US\$|HK\$|NT\$|RMB|CNY|USD|HKD|TWD|EUR|GBP|JPY)|\$|¥|￥|€|£|人民币) ?)?"
    r"(?P<sign2>[+\-−])?\s*(?P<num>\d{1,3}(?:,\d{3})+|\d+)(?P<dec>\.\d+)?"
    r"(?: ?(?P<scale>千亿|百亿|百万|万亿|亿|万|billion|million|bn|mn|(?:k|m|b)(?![a-zA-Z])))?"
    r"(?: ?(?P<unit>bps|bp|pp|pts|pct(?![a-zA-Z])|个?百分点|个?基点|%|％|倍|x(?![a-zA-Z])|nm(?![a-zA-Z])|纳米|(?:(?:USD|HKD|CNY|RMB)_(?:100mn|bn|mn)|(?:USD|HKD|CNY|RMB|TWD|EUR|GBP|JPY))(?![a-zA-Z_])|新台币|美元|港元|港币|欧元|英镑|日元|人民币|元(?![素年旦气件])))?"
    r"(?P<close_paren>\))?)",
    re.IGNORECASE,
)
_RANGE_CONNECTOR_RE = re.compile(r"^\s*(?:[–—~～]|至|到|to)\s*$", re.IGNORECASE)

SCALE_MULTIPLIERS: dict[str, float] = {
    "k": 1e3, "万": 1e4, "m": 1e6, "mn": 1e6, "million": 1e6, "百万": 1e6,
    "亿": 1e8, "b": 1e9, "bn": 1e9, "billion": 1e9, "百亿": 1e10, "千亿": 1e11, "万亿": 1e12,
}
CURRENCY_MAP: dict[str, str] = {
    "$": "USD", "us$": "USD", "usd": "USD", "美元": "USD",
    "hk$": "HKD", "hkd": "HKD", "港元": "HKD", "港币": "HKD",
    "¥": "CNY", "￥": "CNY", "rmb": "CNY", "cny": "CNY", "人民币": "CNY", "元": "CNY",
    "nt$": "TWD", "twd": "TWD", "新台币": "TWD",
    "€": "EUR", "eur": "EUR", "欧元": "EUR", "£": "GBP", "gbp": "GBP", "英镑": "GBP", "jpy": "JPY", "日元": "JPY",
}


class _PerShareUnit(str):
    """Canonical ``"per_share"`` unit string preserving its explicit currency."""

    currency: str | None = None

    def __new__(cls, value: str = "per_share", currency: str | None = None) -> "_PerShareUnit":
        obj = super().__new__(cls, value)
        obj.currency = currency
        return obj


@dataclasses.dataclass
class ExtractedFigure:
    """A single figure extracted from a draft report (PK.9)."""

    id: str
    raw: str
    value: float
    decimals: int
    unit: str
    scale: float
    currency: str | None
    metric: str
    period: str
    label_hint: str
    footnote_id: str | None = None
    footnote_target: str | None = None
    footnote_ids: list[str] = dataclasses.field(default_factory=list)
    footnote_targets: list[str] = dataclasses.field(default_factory=list)
    missing_citations: list[str] = dataclasses.field(default_factory=list)
    duplicate_citations: list[str] = dataclasses.field(default_factory=list)
    location: dict[str, Any] = dataclasses.field(default_factory=dict)
    exempt: bool = False
    exempt_reason: str | None = None
    incidental_category: str = ""

    @property
    def scaled_value(self) -> float:
        return self.value * self.scale


def match_ltm_periods(text: str, *, fullmatch: bool = False) -> list[int]:
    if not text:
        return []
    if fullmatch:
        return [0] if _LTM_EXPR_RE.fullmatch(text.strip()) else []
    return [m.start() for m in _LTM_EXPR_RE.finditer(text)]


_CN_Q_MAP: dict[str, str] = {"一": "1", "二": "2", "三": "3", "四": "4", "1": "1", "2": "2", "3": "3", "4": "4"}


def normalize_period(raw_period: str | None) -> str:
    """Canonicalize period strings (e.g. ``FY26`` -> ``FY2026``, ``FY26Q3`` -> ``3Q26``, ``过去 12 个月`` -> ``LTM``)."""
    if not raw_period:
        return ""
    s = raw_period.strip().upper()
    if len(s) >= 4 and s[-1] in ("E", "A", "F", "P") and s[-2].isdigit():
        s = s[:-1]
    if match_ltm_periods(s, fullmatch=True):
        return "LTM"
    if m := re.match(r"^FY(?:20)?(\d{2})\s*(?:Q([1-4])|([1-4])Q)$", s):
        return f"{m.group(2) or m.group(3)}Q{m.group(1)}"
    if m := re.match(r"^FY(?:20)?(\d{2})\s*(?:H([12])|([12])H)$", s):
        return f"{m.group(2) or m.group(3)}H{m.group(1)}"
    if m := re.match(r"^(?:([1-4])Q|Q([1-4]))\s*FY(?:20)?(\d{2})$", s):
        return f"{m.group(1) or m.group(2)}Q{m.group(3)}"
    if m := re.match(r"^([12])H\s*FY(?:20)?(\d{2})$", s):
        return f"{m.group(1)}H{m.group(2)}"
    if m := re.match(r"^FY(\d{2})$", s):
        return f"FY20{m.group(1)}"
    if m := re.match(r"^FY(\d{4})$", s):
        return f"FY{m.group(1)}"
    if m := re.match(r"^([1-4])Q(?:20)?(\d{2})$", s):
        return f"{m.group(1)}Q{m.group(2)}"
    if m := re.match(r"^Q([1-4])\s*['’]?\s*(?:20)?(\d{2})$", s):
        return f"{m.group(1)}Q{m.group(2)}"
    if m := re.match(r"^(?:20)?(\d{2})\s*年?\s*(?:Q([1-4])|([1-4])Q)$", s):
        return f"{m.group(2) or m.group(3)}Q{m.group(1)}"
    if m := re.match(r"^([12])H(?:20)?(\d{2})$", s):
        return f"{m.group(1)}H{m.group(2)}"
    if m := re.match(r"^(?:20)?(\d{2})\s*H([12])$", s):
        return f"{m.group(2)}H{m.group(1)}"
    if m := re.match(r"^9M(?:20)?(\d{2})$", s):
        return f"9M{m.group(1)}"
    if m := re.match(r"^(?:19|20)(\d{2})\s*年?\s*(?:前三季度|前九个月|前9个月)$", s):
        return f"9M{m.group(1)}"
    if s in ("前三季度", "前九个月", "前9个月", "9M"):
        return "9M"
    if m := re.match(r"^(?:19|20)(\d{2})\s*年?\s*第?([一二三四1-4])季度$", s):
        return f"{_CN_Q_MAP[m.group(2)]}Q{m.group(1)}"
    if m := re.match(r"^(?:19|20)(\d{2})\s*年?\s*(上半年|下半年|全年|财年|年末|年底)$", s):
        yy, kind_cn = m.group(1), m.group(2)
        return f"1H{yy}" if kind_cn == "上半年" else (f"2H{yy}" if kind_cn == "下半年" else f"FY20{yy}")
    if m := re.match(r"^(?:FISCAL(?:\s+YEAR)?\s+)?((?:19|20)\d{2})(?:\s*年)?$", s):
        return f"FY{m.group(1)}"
    return s


def _infer_scale_from_header(header_text: str) -> float:
    if not header_text:
        return 1.0
    for tok, mult in (("万亿", 1e12), ("千亿", 1e11), ("百亿", 1e10), ("亿", 1e8), ("百万", 1e6), ("万", 1e4)):
        if tok in header_text:
            return mult
    low = header_text.lower()
    if re.search(r"(?:(?:usd|hkd|cny|rmb)_100mn\b)", low):
        return 1e8
    if re.search(r"(?:\b(?:billion|bn)\b|(?:usd|hkd|cny|rmb)_bn\b|\$b\b|\(\s*b\s*\)|（\s*b\s*）|\b(?:usd|hkd|cny|rmb)\s*b\b)", low):
        return 1e9
    if re.search(r"(?:\b(?:million|mn)\b|(?:usd|hkd|cny|rmb)_mn\b|\$m\b|\(\s*m\s*\)|（\s*m\s*）|\b(?:usd|hkd|cny|rmb)\s*m\b)", low):
        return 1e6
    if re.search(r"(?:\$k\b|\(\s*k\s*\)|（\s*k\s*）|\b(?:usd|hkd|cny|rmb)\s*k\b)", low):
        return 1e3
    return 1.0


def _infer_currency_from_table_header(header_text: str) -> str | None:
    s = (header_text or "").strip()
    if not s:
        return None
    low = s.lower()
    found: set[str] = set()
    if re.search(r"(?:[（(][^）)]*(?:港元|港币|\bhkd\b|hkd_(?:100mn|bn|mn)|hk\$)[^）)]*[）)]|(?:亿|百万|万)(?:港元|港币)|(?:港元|港币)/股|\bhkd(?:_|(?:\s+))(?:100mn|bn|mn|b|m|k|per\s+share|/sh)\b|hk\$\s*[bmk]\b|单位\s*[：:]\s*[^\n,，;；]*(?:港元|港币|\bhkd\b|hk\$))", low):
        found.add("HKD")
    if re.search(r"(?:[（(][^）)]*(?:美元|\busd\b|usd_(?:100mn|bn|mn)|us\$|\$)[^）)]*[）)]|(?:万亿|千亿|百亿|亿|百万|万)美元|美元/股|\busd(?:_|(?:\s+))(?:100mn|bn|mn|b|m|k|per\s+share|/sh)\b|(?:us\$|\$)\s*[bmk]\b|单位\s*[：:]\s*[^\n,，;；]*(?:美元|\busd\b|us\$|\$))", re.sub(r"hk\$", " ", low)):
        found.add("USD")
    if re.search(r"(?:[（(][^）)]*(?:人民币|亿元|百万元|万元|元/股|\bcny\b|\brmb\b|(?:cny|rmb)_(?:100mn|bn|mn)|[¥￥])[^）)]*[）)]|(?:万亿|千亿|百亿|亿|百万|万)(?:人民币|元)|(?:人民币|元)/股|\b(?:cny|rmb)(?:_|(?:\s+))(?:100mn|bn|mn|b|m|k|per\s+share|/sh)\b|单位\s*[：:]\s*[^\n,，;；]*(?:人民币|亿元|百万元|万元|\bcny\b|\brmb\b|[¥￥]))", low):
        found.add("CNY")
    return next(iter(found)) if len(found) == 1 else None


def _determine_unit_and_scale(
    currency_tok: str | None,
    scale_tok: str | None,
    unit_tok: str | None,
    context_text: str = "",
    header_context: str = "",
) -> tuple[str | None, str, float]:
    """Return ``(currency, canonical_unit, scale_multiplier)``."""
    cur_raw = (currency_tok or "").strip().lower()
    unit_raw = (unit_tok or "").strip().lower()
    scale_raw = (scale_tok or "").strip().lower()

    if unit_raw in ("%", "％", "pct", "pp", "pts", "百分点", "个百分点"):
        return None, "pct", 1.0
    if unit_raw in ("bp", "bps", "基点", "个基点"):
        return None, "bp", 1.0
    if unit_raw in ("x", "倍"):
        return None, "x", 1.0
    if m_cc := re.fullmatch(r"(usd|hkd|cny|rmb)_(100mn|bn|mn)", unit_raw):
        cur_code = "CNY" if m_cc.group(1) == "rmb" else m_cc.group(1).upper()
        mag_code = m_cc.group(2)
        return cur_code, f"{cur_code}_{mag_code}", (1e9 if mag_code == "bn" else (1e8 if mag_code == "100mn" else 1e6))

    if header_context and not cur_raw and not scale_raw and not unit_raw:
        if re.search(r"(?:[%％]|\b(?:pct|bps|bp)\b)", header_context, re.IGNORECASE):
            return None, ("bp" if re.search(r"\b(?:bps|bp)\b", header_context, re.IGNORECASE) else "pct"), 1.0
        if re.search(r"(?:[（(]\s*(?:倍|x)\s*[)）]|估值倍数|市盈率)", header_context, re.IGNORECASE):
            return None, "x", 1.0

    combined_ctx = f"{header_context} {context_text}".strip()
    token_currency = CURRENCY_MAP.get(cur_raw) or CURRENCY_MAP.get(unit_raw)
    currency = token_currency or (_infer_currency_from_table_header(header_context) if header_context else None)
    scale = SCALE_MULTIPLIERS.get(scale_raw, 1.0)
    if scale == 1.0 and header_context:
        scale = _infer_scale_from_header(header_context)

    if scale == 1.0 and combined_ctx and re.search(r"(?:[美港]元/股|港币/股|人民币/股|元/股|每股|\beps\b|per\s+share|/share\b|/sh\b)", combined_ctx, re.IGNORECASE):
        return token_currency, _PerShareUnit("per_share", currency=token_currency), 1.0
    if currency:
        suffix = {1e9: "_bn", 1e6: "_mn", 1e8: "_100mn"}.get(scale, "")
        return currency, f"{currency}{suffix}", scale
    if scale == 1e6:
        return None, "count_mn", scale
    return (None, "count", scale) if scale > 1.0 else (None, "other", 1.0)


_DUPLICATE_CITATION_TARGET = "__DUPLICATE_CITATION__"
_CITATION_SECTION_HEADING_RE = re.compile(r"^##\s+引用\s*$")
_CITATION_ANY_HEADING_RE = re.compile(r"^##\s+引用")
_TOP_HEADING_RE = re.compile(r"^#{1,2}\s+")
_MODEL_FN_CELL_RE = re.compile(
    r"^(model:[^\s,;)}\]>#!]+\.xlsx[#!][^（(\n—–]+?!\$?[A-Za-z]{1,3}\$?\d+)(?=$|[\s（(，,;；—–`])",
    re.IGNORECASE,
)
_MODEL_FN_SHEET_RE = re.compile(
    r"^(model:[^\s,;)}\]>#!]+\.xlsx[#!][^\n（(，,;；—–`]+)",
    re.IGNORECASE,
)


def _extract_footnote_target_token(raw_rhs: str) -> str:
    """Extract the citation target token from a footnote definition RHS, preserving spaces in Excel sheet names."""
    rhs = (raw_rhs or "").strip()
    if not rhs:
        return ""
    if rhs.startswith("`"):
        end_bt = rhs.find("`", 1)
        if end_bt > 1:
            return rhs[1:end_bt].strip()
    if rhs.lower().startswith("model:"):
        if m_cell := _MODEL_FN_CELL_RE.match(rhs):
            return m_cell.group(1).strip().strip("`")
        if m_sheet := _MODEL_FN_SHEET_RE.match(rhs):
            # Keep the whole name (`#2024 年报 - 调整版`); sheet lookup drops trailing commentary
            # only when no sheet carries the full name (`match._resolve_sheet_match`).
            return m_sheet.group(1).strip().strip("`")
    return re.split(r"[\s（(]", rhs, maxsplit=1)[0].strip().strip("`")


def _parse_footnote_namespaces_with_status(markdown_text: str) -> tuple[dict[str, str], dict[str, str], bool]:
    """Parse ``[^id]: target`` and ``## 引用`` ``[引用N]: target`` into separate namespaces."""
    traditional_footnotes: dict[str, str] = {}
    citation_table: dict[str, str] = {}
    in_code = in_html = in_cit = False
    for raw_line in markdown_text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith(("```", "~~~")):
            in_code = not in_code
            continue
        if in_code:
            continue
        if "<!--" in stripped:
            if "-->" not in stripped:
                in_html = True
            continue
        if in_html:
            if "-->" in stripped:
                in_html = False
            continue
        if stripped.startswith("#"):
            if _CITATION_SECTION_HEADING_RE.match(stripped):
                in_cit = True
            elif _TOP_HEADING_RE.match(stripped):
                in_cit = False
            continue
        m = _FOOTNOTE_DEF_RE.match(raw_line)
        is_cit = False
        if not m and in_cit:
            m = _CITATION_DEF_RE.match(raw_line)
            is_cit = m is not None
        if not m:
            continue
        fn_id = re.sub(r"\s+", "", m.group(1).strip()) if is_cit else m.group(1).strip()
        target_tok = _extract_footnote_target_token(m.group(2))
        ns = citation_table if is_cit else traditional_footnotes
        if fn_id in ns:
            if ns[fn_id] == _DUPLICATE_CITATION_TARGET or ns[fn_id] != target_tok:
                ns[fn_id] = _DUPLICATE_CITATION_TARGET
            continue
        ns[fn_id] = target_tok
    return traditional_footnotes, citation_table, bool(citation_table)


def _parse_footnote_namespaces(markdown_text: str) -> tuple[dict[str, str], dict[str, str]]:
    trad, cit, _ = _parse_footnote_namespaces_with_status(markdown_text)
    return trad, cit


def count_unparsed_citations_when_table_missing(markdown_text: str) -> int:
    if not markdown_text:
        return 0
    _, _, has_table = _parse_footnote_namespaces_with_status(markdown_text)
    if has_table:
        return 0
    in_code = in_html = in_cit = False
    count = 0
    for raw_line in markdown_text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith(("```", "~~~")):
            in_code = not in_code
            continue
        if in_code:
            continue
        if "<!--" in stripped:
            if "-->" not in stripped:
                in_html = True
            continue
        if in_html:
            if "-->" in stripped:
                in_html = False
            continue
        if stripped.startswith("#"):
            in_cit = True if _CITATION_ANY_HEADING_RE.match(stripped) else (False if _TOP_HEADING_RE.match(stripped) else in_cit)
            continue
        if in_cit or _FOOTNOTE_DEF_RE.match(raw_line) or _CITATION_DEF_RE.match(raw_line):
            continue
        count += len(_CITATION_REF_RE.findall(_INLINE_CODE_RE.sub(" ", raw_line)))
    return count


def parse_footnotes(markdown_text: str) -> dict[str, str]:
    trad, cit = _parse_footnote_namespaces(markdown_text)
    merged = {(f"^{k}" if _is_citation_id(k) else k): v for k, v in trad.items()}
    merged.update(cit)
    return merged


_BAKED_SCALE_UNITS = frozenset({"USD_mn", "USD_100mn", "USD_bn", "HKD_mn", "HKD_100mn", "HKD_bn", "CNY_mn", "CNY_100mn", "CNY_bn", "count_mn"})
_KNOWN_EXPLICIT_UNITS = _BAKED_SCALE_UNITS | frozenset({"USD", "HKD", "CNY", "pct", "%", "bps", "bp", "x", "per_share", "count", "other"})


def _is_period_cell(s: str) -> bool:
    t = (s or "").strip()
    return bool(t and (_PERIOD_TOKEN_RE.fullmatch(t) or _CN_DATE_RE.fullmatch(t) or match_ltm_periods(t, fullmatch=True)))


def _parse_facts_value_and_unit(
    val_str: str, explicit_unit: str = "", metric_hint: str = "", *, allow_bare_year_int: bool = False
) -> tuple[float, str, str | None] | None:
    cleaned = (val_str or "").strip()
    if not cleaned or _is_period_cell(cleaned):
        return None
    explicit_unit = (explicit_unit or "").strip()
    if explicit_unit and explicit_unit in _KNOWN_EXPLICIT_UNITS:
        try:
            val = float(cleaned.replace(",", "").replace("%", "").strip())
            norm_unit = "pct" if explicit_unit == "%" else ("bps" if explicit_unit == "bp" else explicit_unit)
            cur = norm_unit.split("_")[0] if norm_unit.startswith(("USD", "HKD", "CNY")) else None
            return val, norm_unit, cur
        except ValueError:
            pass
    m = _NUMBER_RE.search(cleaned)
    if not m:
        return None
    num_str, dec_str = (m.group("num") or "").replace(",", ""), m.group("dec") or ""
    if not allow_bare_year_int and not (dec_str or m.group("currency") or m.group("scale") or m.group("unit") or explicit_unit) and _STANDALONE_YEAR_RE.match(num_str):
        return None
    try:
        val = float(num_str + dec_str)
    except ValueError:
        return None
    if (m.group("sign") or "") in ("-", "−") or (m.group("open_paren") and m.group("close_paren")):
        val = -val
    cur, canon_unit, scale = _determine_unit_and_scale(
        m.group("currency"), m.group("scale"), m.group("unit") or explicit_unit,
        context_text=f"{metric_hint} {cleaned}".strip(), header_context=f"{explicit_unit} {cleaned}".strip(),
    )
    if explicit_unit in _KNOWN_EXPLICIT_UNITS and canon_unit in ("other", "count"):
        canon_unit = "pct" if explicit_unit == "%" else ("bps" if explicit_unit == "bp" else explicit_unit)
        if not cur and str(canon_unit).startswith(("USD", "HKD", "CNY")):
            cur = str(canon_unit).split("_")[0]
    if cur in ("USD", "HKD", "CNY") and canon_unit in ("USD", "HKD", "CNY", "count"):
        canon_unit = {1e6: f"{cur}_mn", 1e8: f"{cur}_100mn", 1e9: f"{cur}_bn"}.get(scale, cur if canon_unit == "count" else canon_unit)
    canon_unit_str = str(canon_unit or "other")
    if scale and scale > 1.0 and canon_unit_str not in _BAKED_SCALE_UNITS:
        val *= float(scale)
    return val, canon_unit_str, cur


def _parse_facts_table_header(cells: list[str]) -> tuple[dict[str, int], str] | None:
    col_map: dict[str, int] = {}
    header_unit = ""
    for idx, raw_cell in enumerate(cells):
        m_paren = re.search(r"[（\(]([^）\)]+)[）\)]", raw_cell)
        paren_unit = re.sub(r"^(?:单位\s*[：:]\s*|in\s+)", "", m_paren.group(1).strip(), flags=re.IGNORECASE).strip() if m_paren else ""
        c = re.sub(r"[\s*`]+", "", re.sub(r"[（\(][^）\)]*[）\)]", "", raw_cell)).lower()
        if c in ("id", "key", "编号", "键"):
            col_map.setdefault("id", idx)
        elif c in ("metric", "label", "指标", "项目", "名称"):
            col_map.setdefault("metric", idx)
        elif c in ("period", "期间", "时间", "年度", "季度"):
            col_map.setdefault("period", idx)
        elif c in ("value", "val", "数值", "值", "金额", "数据") and "value" not in col_map:
            col_map["value"] = idx
            if paren_unit:
                header_unit = paren_unit
        elif c in ("unit", "单位"):
            col_map.setdefault("unit", idx)
        elif c in ("ref", "source", "来源", "引用", "出处"):
            col_map.setdefault("ref", idx)
    return (col_map, header_unit) if {"id", "metric", "period", "value", "ref"} <= set(col_map) else None


_DALTON_FACTS_FILE_BLOCK_RE = re.compile(
    r'<!--\s*DALTON-FACTS-FILE\s+path="([^"]+)"\s*-->\s*(.*?)\s*<!--\s*/DALTON-FACTS-FILE\s*-->',
    re.DOTALL,
)


def _parse_single_facts_ledger(facts_markdown: str) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    if not facts_markdown:
        return entries

    for m_comment in re.finditer(r"<!--\s*FACTS-LEDGER\b(.*?)-->", facts_markdown, re.DOTALL):
        body = m_comment.group(1).strip()
        if not body.startswith("{"):
            continue
        try:
            data = json.loads(body)
        except Exception:
            continue
        for item in (data.get("ledger") if isinstance(data, dict) else None) or []:
            if not isinstance(item, dict):
                continue
            row_id = str(item.get("id") or item.get("key") or "").strip()
            if not row_id:
                continue
            metric = str(item.get("metric") or item.get("label") or "").strip()
            period_raw = str(item.get("period") or "").strip()
            ref = str(item.get("ref") or item.get("source") or "").strip()
            explicit_unit = str(item.get("unit") or "").strip()
            raw_val = item.get("value")
            if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
                val, unit = float(raw_val), explicit_unit or "other"
                cur = unit.split("_")[0] if unit.startswith(("USD", "HKD", "CNY")) else None
            else:
                parsed_vu = _parse_facts_value_and_unit(str(raw_val or ""), explicit_unit=explicit_unit, metric_hint=metric, allow_bare_year_int=True)
                if parsed_vu is None:
                    continue
                val, unit, cur = parsed_vu
            entries[row_id] = {"id": row_id, "metric": metric, "period": normalize_period(period_raw) or period_raw, "value": val, "unit": unit, "currency": cur, "ref": ref}

    in_ledger = in_table = header_seen = False
    col_map: dict[str, int] | None = None
    header_unit = ""
    for line in facts_markdown.splitlines():
        stripped = line.strip()
        if "<!-- FACTS-LEDGER" in stripped:
            in_ledger, in_table, header_seen, col_map, header_unit = True, False, False, None, ""
            continue
        if not in_ledger:
            continue
        if (stripped.startswith("<!--") and "END" in stripped.upper()) or stripped.startswith("#"):
            in_ledger = in_table = header_seen = False
            col_map, header_unit = None, ""
            continue
        if not (stripped.startswith("|") and stripped.endswith("|")):
            if in_table:
                in_ledger = in_table = header_seen = False
                col_map, header_unit = None, ""
            continue
        in_table = True
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) < 5 or all(set(c) <= {"-", ":", " "} for c in cells if c):
            continue
        if not header_seen:
            header_seen = True
            hdr_res = _parse_facts_table_header(cells)
            col_map, header_unit = hdr_res if hdr_res is not None else (None, "")
            continue
        if col_map is not None:
            if len(cells) <= max(col_map.values()):
                continue
            row_id, metric, period, val_str, ref = cells[col_map["id"]].strip(), cells[col_map["metric"]].strip(), cells[col_map["period"]].strip(), cells[col_map["value"]].strip(), cells[col_map["ref"]].strip()
            explicit_unit = (cells[col_map["unit"]].strip() if "unit" in col_map else "") or header_unit
            parsed_vu = _parse_facts_value_and_unit(val_str, explicit_unit=explicit_unit, metric_hint=metric, allow_bare_year_int=True) if row_id else None
        elif len(cells) >= 6:
            row_id, metric, period, val_str, explicit_unit, ref = cells[:6]
            parsed_vu = _parse_facts_value_and_unit(val_str, explicit_unit=explicit_unit, metric_hint=metric, allow_bare_year_int=True) if row_id else None
        else:
            row_id, metric, col2, col3, ref = cells[:5]
            if not row_id:
                continue
            if _is_period_cell(col3) and not _is_period_cell(col2):
                parsed_vu, period = _parse_facts_value_and_unit(col2, metric_hint=metric, allow_bare_year_int=True), col3
            elif _is_period_cell(col2) and not _is_period_cell(col3):
                parsed_vu, period = _parse_facts_value_and_unit(col3, metric_hint=metric, allow_bare_year_int=True), col2
            else:
                p2 = _parse_facts_value_and_unit(col2, metric_hint=metric, allow_bare_year_int=False)
                p3 = _parse_facts_value_and_unit(col3, metric_hint=metric, allow_bare_year_int=False)
                parsed_vu, period = (p2, col3) if p2 is not None else ((p3, col2) if p3 is not None else (None, ""))
        if not row_id or parsed_vu is None:
            continue
        val, unit, cur = parsed_vu
        entries[row_id] = {"id": row_id, "metric": metric, "period": normalize_period(period) or period, "value": val, "unit": unit, "currency": cur, "ref": ref}
    return entries


def parse_facts_ledger(facts_markdown: str) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    if not facts_markdown:
        return entries
    for m_block in _DALTON_FACTS_FILE_BLOCK_RE.finditer(facts_markdown):
        norm_p = posixpath.normpath(m_block.group(1).strip()).lstrip("/")
        if not norm_p or norm_p == ".":
            continue
        for row_id, row_dict in _parse_single_facts_ledger(m_block.group(2)).items():
            entries[f"{norm_p}#{row_id}"] = {**row_dict, "scoped_only": True, "facts_path": norm_p}
    remaining = _DALTON_FACTS_FILE_BLOCK_RE.sub("", facts_markdown)
    if remaining.strip():
        entries.update(_parse_single_facts_ledger(remaining))
    return entries


_UNIT_PAREN_STRIP_RE = re.compile(
    r"[（\(]\s*(?:单位\s*[：:]\s*)?(?:亿美元|亿港元|亿元|千万元|百万元|万元|百万美元|百万港元|百万|十亿|千亿|元|美元|港元|人民币|"
    r"%\s*|pct|bps|bp|\$[BMKbmk]?|USD_bn|USD_mn|CNY_bn|CNY_100mn|CNY_mn|HKD_bn|HKD_mn|USD|CNY|RMB|HKD|"
    r"in\s+\$?[BMKbmk]|in\s+(?:billions?|millions?))\s*[）\)]",
    re.IGNORECASE,
)


def _clean_metric_header(header_text: str) -> str:
    return _UNIT_PAREN_STRIP_RE.sub("", header_text).strip(" *") or header_text.strip(" *")


def _is_citation_id(fn_id: str | None) -> bool:
    return bool(fn_id and re.match(r"^(?:回报)?引用\d+$", fn_id.strip()))


def _format_extracted_ref_id(m: re.Match[str]) -> str:
    if m.group(2) is not None:
        return m.group(2).strip()
    raw_id = (m.group(1) or "").strip()
    return f"^{raw_id}" if _is_citation_id(raw_id) else raw_id


def _resolve_footnote_target(
    fn_id: str | None, traditional_footnotes: dict[str, str], citation_table: dict[str, str] | None = None
) -> str | None:
    if not fn_id:
        return None
    s = fn_id.strip()
    cits = citation_table if citation_table is not None else {k: v for k, v in traditional_footnotes.items() if _is_citation_id(k)}
    if _is_citation_id(s):
        target = cits.get(re.sub(r"\s+", "", s)) or cits.get(s)
        if target and target != _DUPLICATE_CITATION_TARGET and (target.startswith(_KNOWN_SOURCE_PREFIXES) or bool(re.match(r"^(?:[\w./-]+[./])?facts\.md#", target, re.IGNORECASE))):
            return target
        return None
    trad_key = s[1:] if s.startswith("^") else s
    if citation_table is None and _is_citation_id(trad_key):
        target = traditional_footnotes.get(f"^{trad_key}")
        if target is not None:
            return None if target == _DUPLICATE_CITATION_TARGET else target
    elif trad_key in traditional_footnotes:
        target = traditional_footnotes[trad_key]
        return None if target == _DUPLICATE_CITATION_TARGET else target
    if re.match(r"^E-?\d+$", trad_key, re.IGNORECASE) or trad_key.upper().startswith("E-"):
        return f"evidence:{trad_key}"
    return trad_key if trad_key.startswith(("evidence:", "run:", "filing:", "attachment:")) else None


def _find_all_footnotes(text: str) -> list[str]:
    return [_format_extracted_ref_id(m) for m in _ANY_FOOTNOTE_REF_RE.finditer(text)]


_SENTENCE_BOUNDARY_RE = re.compile(r"[。！？!?；;]|(?<!\d)\.(?=\s|$)|(?<=\d)\.(?=\s+[A-Z\u4e00-\u9fff\[]|\s*$)")


def _sentence_bounds_for_span(line_text: str, start_pos: int, end_pos: int) -> tuple[int, int]:
    sent_start, sent_end = 0, len(line_text)
    for bm in _SENTENCE_BOUNDARY_RE.finditer(line_text):
        if bm.end() <= start_pos:
            sent_start = max(sent_start, bm.end())
        elif bm.start() >= end_pos:
            sent_end = min(sent_end, bm.start())
            break
    return sent_start, sent_end


def _trailing_header_clause(header: str) -> str:
    s = (header or "").strip()
    if not s or not _SENTENCE_BOUNDARY_RE.search(s):
        return s
    parts = [p.strip() for p in _SENTENCE_BOUNDARY_RE.split(s) if p.strip()]
    return parts[-1] if parts else s


def _find_footnotes_for_span(line_text: str, end_pos: int, start_pos: int | None = None) -> list[str]:
    eff_start = end_pos if start_pos is None else start_pos
    sent_start, sent_end = _sentence_bounds_for_span(line_text, eff_start, end_pos)
    matches = [(m.start(), m.end(), _format_extracted_ref_id(m)) for m in _ANY_FOOTNOTE_REF_RE.finditer(line_text) if m.start() >= sent_start and m.end() <= sent_end]
    if not matches:
        return []
    clusters: list[tuple[int, int, list[str]]] = []
    idx = 0
    while idx < len(matches):
        c_start, c_end, c_ids = matches[idx][0], matches[idx][1], [matches[idx][2]]
        k = idx + 1
        while k < len(matches) and re.fullmatch(r"[\s,，、/]*", line_text[matches[k - 1][1] : matches[k][0]]):
            c_end, k = matches[k][1], k + 1
            c_ids.append(matches[k - 1][2])
        clusters.append((c_start, c_end, c_ids))
        idx = k
    for c_start, _c_end, c_ids in clusters:
        if c_start >= end_pos - 1:
            return c_ids
    preceding = [c_ids for _c_start, c_end, c_ids in clusters if c_end <= eff_start + 1]
    return preceding[-1] if preceding else []


def _resolve_footnote_bundle(
    fn_ids: list[str],
    traditional_footnotes: dict[str, str],
    citation_table: dict[str, str] | None = None,
    *,
    citation_table_missing: bool = False,
) -> tuple[str | None, str | None, list[str], list[str], list[str], list[str]]:
    cits = citation_table if citation_table is not None else {k: v for k, v in traditional_footnotes.items() if _is_citation_id(k)}
    kept_fn_ids: list[str] = []
    targets: list[str] = []
    missing_citations: list[str] = []
    duplicate_citations: list[str] = []
    for fid in fn_ids:
        if _is_citation_id(fid):
            if citation_table_missing:
                continue
            kept_fn_ids.append(fid)
            s = re.sub(r"\s+", "", fid.strip())
            if (cits.get(s) or cits.get(fid.strip())) == _DUPLICATE_CITATION_TARGET:
                if f"[{s}]" not in duplicate_citations:
                    duplicate_citations.append(f"[{s}]")
                continue
            target = _resolve_footnote_target(fid, traditional_footnotes, cits)
            if target is not None:
                if target not in targets:
                    targets.append(target)
            elif f"[{s}]" not in missing_citations:
                missing_citations.append(f"[{s}]")
        else:
            kept_fn_ids.append(fid)
            trad_key = fid.strip()[1:] if fid.strip().startswith("^") else fid.strip()
            raw_entry = traditional_footnotes.get(f"^{trad_key}") if (citation_table is None and _is_citation_id(trad_key)) else traditional_footnotes.get(trad_key)
            if raw_entry == _DUPLICATE_CITATION_TARGET:
                if f"[^{trad_key}]" not in duplicate_citations:
                    duplicate_citations.append(f"[^{trad_key}]")
                continue
            target = _resolve_footnote_target(fid, traditional_footnotes, cits)
            if target is not None and target not in targets:
                targets.append(target)
    return (kept_fn_ids[0] if kept_fn_ids else None), (targets[0] if targets else None), kept_fn_ids, targets, missing_citations, duplicate_citations


def _split_md_table_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _is_separator_row(cells: list[str]) -> bool:
    return any(c.strip() for c in cells) and all(bool(re.match(r"^:?-{2,}:?$", c.strip())) for c in cells if c.strip())


_EXCLUDED_MASK_PATTERNS = (
    _INLINE_CODE_RE, _MARKDOWN_LINK_RE, _ANY_FOOTNOTE_REF_RE, _CITATION_RANGE_RE,
    _SEC_ACCESSION_RE, _EXHIBIT_ITEM_RE, _HYPHEN_DOC_CODE_RE, _ISO_DATE_RE,
    _CN_DATE_RE, _EN_DATE_RE, _CONTEXT_SHORT_DATE_RE, _YEAR_RANGE_RE,
    _CALL_TIME_RE, _CLOCK_TIME_RE, _BATCH_CODE_RE, _FILING_FORM_RE,
    _TICKER_CODE_RE, _ENTITY_ID_RE, _PERIOD_TOKEN_RE, _STANDALONE_QUARTER_RE, _SECTION_REF_RE,
)


def _mask_excluded_spans(line: str) -> str:
    """Replace explicit structural non-data tokens with spaces."""
    chars = list(line)
    for pattern in _EXCLUDED_MASK_PATTERNS:
        current = "".join(chars)
        for m in pattern.finditer(current):
            for i in range(m.start(), m.end()):
                chars[i] = " "
    return "".join(chars)


def _extract_line_periods(text: str) -> list[tuple[int, str]]:
    period_scan = text
    for pat in (_INLINE_CODE_RE, _MARKDOWN_LINK_RE, _ANY_FOOTNOTE_REF_RE, _FILING_FORM_RE):
        period_scan = pat.sub(lambda m: " " * len(m.group(0)), period_scan)
    return sorted([(pm.start(), normalize_period(pm.group(1))) for pm in _PERIOD_TOKEN_RE.finditer(period_scan)] + [(pos, "LTM") for pos in match_ltm_periods(period_scan)])


def _resolve_period_for_number_span(
    text: str, line_periods: list[tuple[int, str]], *, num_start: int, num_end: int, sent_start: int, sent_end: int, fallback_period: str = "", fallback_explicit: bool = False
) -> tuple[str, bool]:
    if line_periods:
        preceding = [p for pos, p in line_periods if sent_start <= pos <= num_start]
        if preceding:
            return preceding[-1], True
        following = [p for pos, p in line_periods if num_start < pos < sent_end and not re.search(r"[。；;，,、]", text[num_end:pos])]
        if following:
            return following[0], True
        if not fallback_explicit:
            prev_any = [p for pos, p in line_periods if pos <= num_start]
            if prev_any:
                return prev_any[-1], False
    return fallback_period, fallback_explicit


_PCT_UNIT_TOKENS = frozenset({"%", "％", "pct", "pp", "pts", "百分点", "个百分点"})
_BP_UNIT_TOKENS = frozenset({"bp", "bps", "基点", "个基点"})


def _merge_range_number_matches(source_text: str, matches: list[re.Match[str]]) -> list[tuple[re.Match[str], re.Match[str] | None, bool]]:
    """Group adjacent ``_NUMBER_RE`` matches that form a numeric range (e.g. ``8-12 亿港元``)."""
    out: list[tuple[re.Match[str], re.Match[str] | None, bool]] = []
    idx = 0
    ub = lambda u: "pct" if u in _PCT_UNIT_TOKENS else ("bp" if u in _BP_UNIT_TOKENS else ("x" if u in ("x", "倍") else u))
    while idx < len(matches):
        m1 = matches[idx]
        if idx + 1 < len(matches):
            m2 = matches[idx + 1]
            between = source_text[m1.end() : m2.start()]
            hyphen_abs = (
                m2.group("sign") == "-" and not m2.group("open_paren") and m2.start() + 1 < len(source_text)
                and source_text[m2.start()] == "-" and not (m1.group("open_paren") and m1.group("close_paren"))
                and (
                    (between == "" and (source_text[m2.start() + 1].isdigit() or bool(m2.group("currency"))))
                    or (between == " " and source_text[m2.start() + 1] == " ")
                )
            )
            if _RANGE_CONNECTOR_RE.match(between) or hyphen_abs:
                b1, b2 = ub((m1.group("unit") or "").strip().lower()), ub((m2.group("unit") or "").strip().lower())
                s1, s2 = (m1.group("scale") or "").lower(), (m2.group("scale") or "").lower()
                c1, c2 = (m1.group("currency") or "").lower(), (m2.group("currency") or "").lower()
                bare_yr = lambda m: not (m.group("dec") or m.group("currency") or m.group("scale") or m.group("unit")) and bool(_STANDALONE_YEAR_RE.match(m.group("num").replace(",", "")))
                if (not b1 or not b2 or b1 == b2) and (not c1 or not c2 or CURRENCY_MAP.get(c1) == CURRENCY_MAP.get(c2)) and (not s1 or not s2 or SCALE_MULTIPLIERS.get(s1) == SCALE_MULTIPLIERS.get(s2)) and not (bare_yr(m1) or bare_yr(m2)):
                    out.append((m1, m2, hyphen_abs))
                    idx += 2
                    continue
        out.append((m1, None, False))
        idx += 1
    return out


def _parse_number_or_range(
    source_text: str, nm: re.Match[str], nm2: re.Match[str] | None, hyphen_abs: bool
) -> tuple[float, int, str, str | None, str | None, str | None, float | None, float | None, bool]:
    """Parse literal explicit signs (+/-/(x)) and optional range endpoints without regex direction guessing."""
    dec_str1, sign1 = nm.group("dec") or "", nm.group("sign") or nm.group("sign2")
    has_p1 = bool(nm.group("open_paren") and nm.group("close_paren"))
    val1, dec1, has_exp = float(nm.group("num").replace(",", "") + dec_str1), (len(dec_str1) - 1 if dec_str1 else 0), bool(sign1 or has_p1)
    if sign1 in ("-", "−") or has_p1:
        val1 = -val1
    if nm2 is not None:
        dec_str2, sign2 = nm2.group("dec") or "", (None if hyphen_abs else (nm2.group("sign") or nm2.group("sign2")))
        val2, dec = float(nm2.group("num").replace(",", "") + dec_str2), max(dec1, len(dec_str2) - 1 if dec_str2 else 0)
        wrap_paren = bool(nm.group("open_paren") and not nm.group("close_paren") and nm2.group("close_paren") and not nm2.group("open_paren"))
        if wrap_paren:
            val1, val2, has_exp = -abs(val1), -abs(val2), True
        elif sign2 in ("-", "−") or (nm2.group("open_paren") and nm2.group("close_paren")):
            val2 = -val2
        return (round((val1 + val2) / 2.0, dec + 1), dec, source_text[nm.start() : nm2.start() + len(nm2.group("full").rstrip())].strip(), nm.group("currency") or nm2.group("currency"), nm.group("scale") or nm2.group("scale"), nm.group("unit") or nm2.group("unit"), min(val1, val2), max(val1, val2), has_exp)
    return (val1, dec1, nm.group("full").strip(), nm.group("currency"), nm.group("scale"), nm.group("unit"), None, None, has_exp)


def _is_bare_standalone_year(
    num_str: str, dec_str: str, cur_tok: str | None, scale_tok: str | None, unit_tok: str | None,
    has_explicit_sign: bool, is_range: bool, resolved_currency: str | None = None, resolved_unit: str = "other", resolved_scale: float = 1.0,
) -> bool:
    if is_range or dec_str or has_explicit_sign or cur_tok or scale_tok or unit_tok:
        return False
    if resolved_currency or resolved_scale != 1.0 or resolved_unit not in ("", "other"):
        return False
    return bool(_STANDALONE_YEAR_RE.match(num_str))


def extract_figures(markdown_text: str) -> list[ExtractedFigure]:
    """Extract all figures, ranges, locations, headers, and citation bindings from Markdown prose and tables."""
    trad_fns, cit_table, has_cit_table = _parse_footnote_namespaces_with_status(markdown_text)
    cit_missing = not has_cit_table
    lines = markdown_text.splitlines()
    figures: list[ExtractedFigure] = []

    def _emit_fig(
        *, raw: str, val: float, decimals: int, unit: str, scale: float, currency: str | None,
        metric: str, period: str, fn_list: list[str], loc: dict[str, Any],
        range_lo: float | None = None, range_hi: float | None = None, has_exp: bool = False,
        exempt: bool = False, exempt_reason: str | None = None,
    ) -> None:
        fn_id, fn_target, fn_ids, fn_targets, missing_cits, dup_cits = _resolve_footnote_bundle(
            fn_list, trad_fns, cit_table, citation_table_missing=cit_missing
        )
        if range_lo is not None and range_hi is not None:
            loc["range_low"], loc["range_high"] = range_lo, range_hi
        if has_exp:
            loc["has_explicit_sign"] = True
        figures.append(ExtractedFigure(
            id=f"F-{len(figures) + 1:03d}", raw=raw, value=val, decimals=decimals, unit=unit, scale=scale,
            currency=currency, metric=metric, period=period, label_hint="reported",
            footnote_id=fn_id, footnote_target=fn_target, footnote_ids=fn_ids, footnote_targets=fn_targets,
            missing_citations=missing_cits, duplicate_citations=dup_cits, location=loc,
            exempt=exempt, exempt_reason=exempt_reason,
        ))

    in_code = in_html = in_cit = False
    sec_period = sec_title = last_cap = table_cap = ""
    heading_stack: list[tuple[int, str]] = []
    table_headers: list[str] | None = None
    table_shared_fns: list[str] = []

    i = 0
    while i < len(lines):
        raw_line, line_no, stripped = lines[i], i + 1, lines[i].strip()
        if stripped.startswith(("```", "~~~")):
            in_code = not in_code
            i += 1
            continue
        if in_code:
            i += 1
            continue
        if "<!--" in stripped or in_html:
            in_html = "-->" not in stripped
            i += 1
            continue
        if _FOOTNOTE_DEF_RE.match(raw_line) or _CITATION_DEF_RE.match(raw_line):
            i += 1
            continue

        if stripped.startswith("#"):
            in_cit = True if _CITATION_SECTION_HEADING_RE.match(stripped) else (False if _TOP_HEADING_RE.match(stripped) else in_cit)
            h_txt = _HEADING_PREFIX_RE.sub("", stripped).strip()
            hm = _HEADING_LEVEL_RE.match(stripped)
            lvl = len(hm.group(1)) if hm else 2
            while heading_stack and heading_stack[-1][0] >= lvl:
                heading_stack.pop()
            if h_txt:
                heading_stack.append((lvl, h_txt))
            if stripped.startswith("## ") or not sec_title:
                sec_title = h_txt
            if pm := _PERIOD_TOKEN_RE.search(h_txt):
                sec_period = normalize_period(pm.group(1))
            last_cap, table_headers, table_shared_fns, table_cap = h_txt, None, [], ""
            if in_cit:
                i += 1
                continue
            scan_line = _HEADING_PREFIX_RE.sub(lambda m: " " * len(m.group(0)), raw_line)
        else:
            if in_cit:
                i += 1
                continue
            scan_line = _LIST_PREFIX_RE.sub(lambda m: " " * len(m.group(0)), raw_line)

        if not stripped:
            table_headers, table_shared_fns, table_cap = None, [], ""
            i += 1
            continue

        section_chain = " > ".join(h for _, h in heading_stack) or sec_title

        # Markdown table handling
        if stripped.startswith("|") and stripped.endswith("|"):
            cells = _split_md_table_row(stripped)
            if table_headers is None and i + 1 < len(lines) and lines[i + 1].strip().startswith("|") and _is_separator_row(_split_md_table_row(lines[i + 1])):
                table_headers, table_cap = cells, last_cap
                table_shared_fns = _find_all_footnotes(stripped) or table_shared_fns
                for hdr_cell in cells:
                    if not _SENTENCE_BOUNDARY_RE.search(hdr_cell):
                        continue
                    hdr_periods = _extract_line_periods(hdr_cell)
                    for nm in _NUMBER_RE.finditer(_mask_excluded_spans(hdr_cell)):
                        if any(sm.start() <= nm.start() and nm.end() <= sm.end() for sm in _STRUCTURAL_COUNT_RE.finditer(hdr_cell)):
                            continue
                        num_str, dec_str = nm.group("num").replace(",", ""), nm.group("dec") or ""
                        val, dec, raw_tok, cur_t, scale_t, unit_t, _, _, has_exp = _parse_number_or_range(hdr_cell, nm, None, False)
                        raw_end = nm.start() + len(nm.group("full").rstrip())
                        s_st, s_en = _sentence_bounds_for_span(hdr_cell, nm.start(), raw_end)
                        cur, unit, scale = _determine_unit_and_scale(cur_t, scale_t, unit_t, context_text=hdr_cell[s_st:s_en])
                        if _is_bare_standalone_year(num_str, dec_str, cur_t, scale_t, unit_t, has_exp, False, cur, unit, scale):
                            continue
                        eff_p, p_exp = _resolve_period_for_number_span(hdr_cell, hdr_periods, num_start=nm.start(), num_end=nm.end(), sent_start=s_st, sent_end=s_en, fallback_period=sec_period)
                        _emit_fig(
                            raw=raw_tok, val=val, decimals=dec, unit=unit, scale=scale, currency=cur,
                            metric=_clean_metric_header(hdr_cell[s_st:s_en]), period=eff_p,
                            fn_list=_find_footnotes_for_span(hdr_cell, raw_end, start_pos=nm.start()),
                            loc={"line": line_no, "table": True, "row": "", "col": _ANY_FOOTNOTE_REF_RE.sub("", hdr_cell).strip(" *"), "sentence": stripped, "section": sec_title, "section_chain": section_chain, "period_explicit": p_exp, "char_start": nm.start(), "char_end": raw_end, "cell_text": hdr_cell},
                            has_exp=has_exp,
                        )
                i += 2
                continue
            if _is_separator_row(cells):
                i += 1
                continue
            if table_headers is not None and cells:
                row_header = _ANY_FOOTNOTE_REF_RE.sub("", cells[0]).strip(" *—–-•·")
                if row_header.lower() in ("来源", "数据来源", "source", "sources"):
                    table_shared_fns = _find_all_footnotes(stripped) or table_shared_fns
                    i += 1
                    continue
                row_fns = _find_all_footnotes(cells[0])
                th0 = _ANY_FOOTNOTE_REF_RE.sub("", table_headers[0]).strip(" *") if table_headers else ""
                start_col = 0 if (len(cells) == 1 or (_NUMBER_RE.search(_mask_excluded_spans(cells[0])) and not _PERIOD_TOKEN_RE.fullmatch(row_header) and (_SENTENCE_BOUNDARY_RE.search(cells[0]) or (th0 and th0.lower() not in ("指标", "项目", "metric", "item", "期间", "period"))))) else 1
                cap_unit_ctx = table_cap if re.search(r"(?:单位|unit|\bin\s+\$|\bin\s+(?:billions?|millions?))", table_cap, re.IGNORECASE) else ""

                for col_idx in range(start_col, len(cells)):
                    cell_text = cells[col_idx]
                    col_header = _ANY_FOOTNOTE_REF_RE.sub("", table_headers[col_idx]).strip(" *") if col_idx < len(table_headers) else ""
                    col_fns = _find_all_footnotes(table_headers[col_idx]) if col_idx < len(table_headers) else []
                    eff_row_hdr = "" if col_idx == 0 else row_header
                    row_cl, col_cl = _trailing_header_clause(eff_row_hdr), _trailing_header_clause(col_header)
                    clean_r, clean_c = _clean_metric_header(row_cl), _clean_metric_header(col_cl)
                    p_col, p_row = _PERIOD_TOKEN_RE.search(col_cl), _PERIOD_TOKEN_RE.search(row_cl)
                    cell_p_exp = bool(p_col or p_row)
                    if p_col:
                        period = normalize_period(p_col.group(1))
                        c_no_p = _PERIOD_TOKEN_RE.sub("", clean_c).strip(" ()（）-")
                        metric = f"{clean_r} {c_no_p}".strip() if (clean_r and c_no_p) else (clean_r or c_no_p or clean_c)
                    elif p_row:
                        period = normalize_period(p_row.group(1))
                        r_no_p = _PERIOD_TOKEN_RE.sub("", clean_r).strip(" ()（）-")
                        metric = f"{r_no_p} {clean_c}".strip() if r_no_p else clean_c
                    else:
                        period = sec_period
                        metric = f"{clean_r} ({clean_c})".strip(" ()") if (clean_r and clean_c) else (clean_r or clean_c)
                    header_ctx = f"{row_cl} {col_cl} {th0} {cap_unit_ctx}".strip()
                    cell_periods = _extract_line_periods(cell_text)
                    for nm, nm2, hyphen_abs in _merge_range_number_matches(cell_text, list(_NUMBER_RE.finditer(_mask_excluded_spans(cell_text)))):
                        num_str, dec_str = nm.group("num").replace(",", ""), nm.group("dec") or ""
                        sp_st, sp_en = nm.start(), (nm2.end() if nm2 is not None else nm.end())
                        raw_end = (nm2.start() + len(nm2.group("full").rstrip())) if nm2 is not None else (nm.start() + len(nm.group("full").rstrip()))
                        val, dec, raw_tok, cur_t, scale_t, unit_t, r_lo, r_hi, has_exp = _parse_number_or_range(cell_text, nm, nm2, hyphen_abs)
                        s_st, s_en = _sentence_bounds_for_span(cell_text, sp_st, raw_end)
                        cur, unit, scale = _determine_unit_and_scale(cur_t, scale_t, unit_t, context_text=f"{cell_text[s_st:s_en]} {row_cl} {col_cl}".strip(), header_context=header_ctx)
                        if _is_bare_standalone_year(num_str, dec_str, cur_t, scale_t, unit_t, has_exp, nm2 is not None, cur, unit, scale):
                            continue
                        eff_p, eff_p_exp = (period, cell_p_exp)
                        if not cell_p_exp or s_st != 0:
                            eff_p, eff_p_exp = _resolve_period_for_number_span(cell_text, cell_periods, num_start=sp_st, num_end=sp_en, sent_start=s_st, sent_end=s_en, fallback_period=period, fallback_explicit=(cell_p_exp if s_st == 0 else False))
                        _emit_fig(
                            raw=raw_tok, val=val, decimals=dec, unit=unit, scale=scale, currency=cur,
                            metric=metric, period=eff_p,
                            fn_list=_find_footnotes_for_span(cell_text, raw_end, start_pos=sp_st) or row_fns or col_fns or table_shared_fns,
                            loc={"line": line_no, "table": True, "row": eff_row_hdr, "col": col_header, "sentence": stripped, "section": sec_title, "section_chain": section_chain, "period_explicit": eff_p_exp, "char_start": sp_st, "char_end": raw_end, "cell_text": cell_text},
                            range_lo=r_lo, range_hi=r_hi, has_exp=has_exp,
                        )
                i += 1
                continue
        else:
            table_headers, table_shared_fns, table_cap = None, [], ""
            if len(stripped) <= 80:
                last_cap = stripped

        # Prose line scanning
        masked = _mask_excluded_spans(scan_line)
        for sm in _STRUCTURAL_COUNT_RE.finditer(scan_line):
            masked = masked[: sm.start()] + (" " * (sm.end() - sm.start())) + masked[sm.end() :]
        line_periods = _extract_line_periods(scan_line)
        merged_prose = _merge_range_number_matches(scan_line, list(_NUMBER_RE.finditer(masked)))
        for nm_idx, (nm, nm2, hyphen_abs) in enumerate(merged_prose):
            num_str, dec_str = nm.group("num").replace(",", ""), nm.group("dec") or ""
            sp_st, sp_en = nm.start(), (nm2.end() if nm2 is not None else nm.end())
            raw_end = (nm2.start() + len(nm2.group("full").rstrip())) if nm2 is not None else (nm.start() + len(nm.group("full").rstrip()))
            val, dec, raw_tok, cur_t, scale_t, unit_t, r_lo, r_hi, has_exp = _parse_number_or_range(scan_line, nm, nm2, hyphen_abs)
            s_st, s_en = _sentence_bounds_for_span(scan_line, sp_st, raw_end)
            prev_end = (merged_prose[nm_idx - 1][1] or merged_prose[nm_idx - 1][0]).end() if nm_idx > 0 else 0
            next_st = merged_prose[nm_idx + 1][0].start() if nm_idx + 1 < len(merged_prose) else len(scan_line)
            ctx_l = scan_line[max(s_st, prev_end, sp_st - 25) : sp_st]
            for sep in ("。", "；", ";", "，", ",", "（", "("):
                if sep in ctx_l:
                    ctx_l = ctx_l.rsplit(sep, 1)[-1]
            ctx_r = scan_line[sp_en : min(s_en, next_st, sp_en + 15)]
            for sep in ("。", "；", ";", "，", ",", "）", ")"):
                if sep in ctx_r:
                    ctx_r = ctx_r.split(sep, 1)[0]
            cur, unit, scale = _determine_unit_and_scale(cur_t, scale_t, unit_t, context_text=f"{ctx_l}{scan_line[sp_st:sp_en]}{ctx_r}")
            if _is_bare_standalone_year(num_str, dec_str, cur_t, scale_t, unit_t, has_exp, nm2 is not None, cur, unit, scale):
                continue
            eff_p, p_exp = _resolve_period_for_number_span(scan_line, line_periods, num_start=sp_st, num_end=sp_en, sent_start=s_st, sent_end=s_en, fallback_period=sec_period)
            lead_ws = len(raw_line) - len(raw_line.lstrip())
            _emit_fig(
                raw=raw_tok, val=val, decimals=dec, unit=unit, scale=scale, currency=cur,
                metric="", period=eff_p,
                fn_list=_find_footnotes_for_span(raw_line, raw_end, start_pos=sp_st),
                loc={"line": line_no, "table": False, "row": None, "col": None, "sentence": stripped, "section": sec_title, "section_chain": section_chain, "period_explicit": p_exp, "char_start": max(0, sp_st - lead_ws), "char_end": max(0, raw_end - lead_ws)},
                range_lo=r_lo, range_hi=r_hi, has_exp=has_exp,
                exempt=False, exempt_reason=None,
            )
        i += 1
    return figures


_CONTEXT_PREFIX_MAX_CHARS = 2000


def _build_section_context_prefix(
    sec_chain: str, section_paras: list[tuple[int, str]], *, max_chars: int = _CONTEXT_PREFIX_MAX_CHARS
) -> str:
    """Build full upstream prose context for a paragraph (section chain + lead & preceding prose)."""
    if not section_paras:
        return sec_chain
    all_texts = [p for _, p in section_paras]
    if sum(len(p) for p in all_texts) <= max_chars:
        chosen = all_texts
    else:
        keep_indices: set[int] = set()
        seen_lvls: set[int] = set()
        for idx, (lvl, _) in enumerate(section_paras):
            if lvl not in seen_lvls:
                keep_indices.add(idx)
                seen_lvls.add(lvl)
        used = sum(len(section_paras[idx][1]) for idx in keep_indices)
        for idx in range(len(section_paras) - 1, -1, -1):
            if idx in keep_indices:
                continue
            p_len = len(section_paras[idx][1])
            if used + p_len <= max_chars or idx == len(section_paras) - 1:
                keep_indices.add(idx)
                used += p_len
        chosen = [section_paras[idx][1] for idx in sorted(keep_indices)]
    return "\n".join(p for p in ([sec_chain] if sec_chain else []) + chosen if p)


@dataclasses.dataclass(frozen=True)
class ParagraphBlock:
    """Content-hashed paragraph or whole table in a Markdown draft (independent of line numbers)."""

    para_hash: str
    start_line: int
    end_line: int
    section_title: str
    section_period: str
    text: str
    is_table_row: bool = False
    section_chain: str = ""
    context_prefix: str = ""
    referenced_targets: tuple[str, ...] = ()


def compute_paragraph_blocks(markdown_text: str) -> tuple[list[ParagraphBlock], dict[int, ParagraphBlock]]:
    """Split ``markdown_text`` into content-hashed paragraph & whole-table blocks bound to full upstream prose context."""
    trad_fns, cit_table, has_cit_table = _parse_footnote_namespaces_with_status(markdown_text)
    lines = markdown_text.splitlines()
    blocks: list[ParagraphBlock] = []
    line_to_block: dict[int, ParagraphBlock] = {}
    in_code = in_html = in_cit = False
    sec_title = sec_period = last_cap = table_cap = ""
    heading_stack: list[tuple[int, str]] = []
    section_paras: list[tuple[int, str]] = []
    cur_lvl = 2
    para_lines: list[tuple[int, str]] = []
    table_lines: list[tuple[int, str]] = []

    def _emit(s_line: int, e_line: int, text: str, *, is_tbl: bool = False, hdr: str = "", record_context: bool = True) -> None:
        fn_map: dict[str, str] = {}
        resolved_targets: list[str] = []
        for fid in _find_all_footnotes(text):
            if _is_citation_id(fid) and not has_cit_table:
                fn_map[fid] = "__MISSING_TABLE__"
                continue
            tgt = _resolve_footnote_target(fid, trad_fns, cit_table)
            raw_e = cit_table.get(re.sub(r"\s+", "", fid.strip())) if _is_citation_id(fid) else trad_fns.get(fid.lstrip("^"))
            if tgt is not None:
                fn_map[fid] = tgt
                if tgt not in resolved_targets:
                    resolved_targets.append(tgt)
            else:
                fn_map[fid] = "__DUP__" if raw_e == _DUPLICATE_CITATION_TARGET else "__MISSING__"
        sec_chain = " > ".join(h for _, h in heading_stack) or sec_title
        all_preceding = [p for _, p in section_paras]
        ctx_prefix = _build_section_context_prefix(sec_chain, section_paras)
        h = hashlib.sha256(json.dumps({
            "section": sec_title, "section_chain": sec_chain, "section_period": sec_period,
            "context_prefix": ctx_prefix, "preceding_context": all_preceding,
            "header": hdr, "text": text, "footnotes": fn_map,
        }, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        blk = ParagraphBlock(h, s_line, e_line, sec_title, sec_period, text, is_tbl, sec_chain, ctx_prefix, tuple(sorted(resolved_targets)))
        blocks.append(blk)
        for lno in range(s_line, e_line + 1):
            line_to_block[lno] = blk
        if record_context and not is_tbl:
            clean_para = text.strip()
            if clean_para:
                section_paras.append((cur_lvl, clean_para))

    def _flush() -> None:
        nonlocal table_cap
        if para_lines:
            _emit(para_lines[0][0], para_lines[-1][0], "\n".join(t for _, t in para_lines))
            para_lines.clear()
        if table_lines:
            _emit(table_lines[0][0], table_lines[-1][0], "\n".join(t for _, t in table_lines), is_tbl=True, hdr=table_cap, record_context=False)
            table_lines.clear()
            table_cap = ""

    for idx, raw_line in enumerate(lines):
        line_no, stripped = idx + 1, raw_line.strip()
        if stripped.startswith(("```", "~~~")):
            _flush()
            in_code = not in_code
            continue
        if in_code:
            continue
        if "<!--" in stripped or in_html:
            if "<!--" in stripped:
                _flush()
            in_html = "-->" not in stripped
            continue
        if not stripped or _FOOTNOTE_DEF_RE.match(raw_line) or _CITATION_DEF_RE.match(raw_line):
            _flush()
            continue
        if stripped.startswith("#"):
            _flush()
            in_cit = True if _CITATION_SECTION_HEADING_RE.match(stripped) else (False if _TOP_HEADING_RE.match(stripped) else in_cit)
            h_txt = _HEADING_PREFIX_RE.sub("", stripped).strip()
            hm = _HEADING_LEVEL_RE.match(stripped)
            cur_lvl = len(hm.group(1)) if hm else 2
            while heading_stack and heading_stack[-1][0] >= cur_lvl:
                heading_stack.pop()
            if h_txt:
                heading_stack.append((cur_lvl, h_txt))
            section_paras = [(lvl, p) for lvl, p in section_paras if lvl < cur_lvl]
            if stripped.startswith("## ") or not sec_title:
                sec_title = h_txt
            if pm := _PERIOD_TOKEN_RE.search(h_txt):
                sec_period = normalize_period(pm.group(1))
            last_cap = h_txt
            if not in_cit:
                _emit(line_no, line_no, stripped, record_context=False)
            continue
        if in_cit:
            continue
        if stripped.startswith("|") and stripped.endswith("|"):
            if para_lines:
                _flush()
            if not table_lines:
                table_cap = last_cap
            table_lines.append((line_no, stripped))
            continue
        if table_lines:
            _flush()
        if len(stripped) <= 80:
            last_cap = stripped
        para_lines.append((line_no, raw_line))
    _flush()
    return blocks, line_to_block
