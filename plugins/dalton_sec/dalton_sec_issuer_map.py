"""Public stdlib-only reader and classifier for ``sec_issuer_map.json``.

Shared by ``plugins/dalton_sec/dalton_sec_mcp_server.py`` and
``src/dalton/autonomy/probes/sec.py`` without importing ``mcp`` or ``src``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

DEFAULT_SEC_ISSUER_MAP_PATH: Path = Path(__file__).resolve().with_name("sec_issuer_map.json")

_A_SHARE_RE = re.compile(r"^(?:\d{6}\.(?:SH|SZ|SS|BJ)|(?:SH|SZ|BJ)\d{6})$", re.IGNORECASE)
_HK_RE = re.compile(r"^(?:HK:)?0*(\d{1,5})(?:\.HK)?$", re.IGNORECASE)


def _hk_candidates(raw: str) -> tuple[str, ...]:
    m_hk = _HK_RE.fullmatch(raw)
    if not m_hk:
        return ()
    if not (
        raw.endswith(".HK")
        or raw.startswith("HK:")
        or (raw.isdigit() and len(raw) == 5 and raw.startswith("0"))
    ):
        return ()
    num = int(m_hk.group(1))
    return (f"{num:04d}.HK", f"{num}.HK", f"{num:05d}", f"HK:{num:04d}", f"HK:{num:05d}")


class SecIssuerMap:
    """Parsed view of ``sec_issuer_map.json``."""

    __slots__ = ("dual_listed", "confirmed_non_sec", "non_sec_market_patterns")

    def __init__(
        self,
        *,
        dual_listed: dict[str, str],
        confirmed_non_sec: frozenset[str],
        non_sec_market_patterns: tuple[tuple[re.Pattern[str], str], ...],
    ) -> None:
        self.dual_listed = dual_listed
        self.confirmed_non_sec = confirmed_non_sec
        self.non_sec_market_patterns = non_sec_market_patterns

    def detect_non_sec_market(self, ticker: str | None) -> str | None:
        """Return a market label when ``ticker`` matches a non-US exchange format."""
        raw = str(ticker or "").strip()
        if not raw:
            return None
        for pat, label in self.non_sec_market_patterns:
            if pat.fullmatch(raw):
                return label
        return None

    def resolve_alias(self, ticker: str | None) -> str | None:
        """Resolve a known dual-listed / ADR ticker (e.g. ``9988.HK``) to its SEC ticker."""
        raw = str(ticker or "").strip().upper()
        if not raw:
            return None
        if raw in self.dual_listed:
            return self.dual_listed[raw]
        for cand in _hk_candidates(raw):
            if cand in self.dual_listed:
                return self.dual_listed[cand]
        return None

    def is_confirmed_non_sec(self, ticker: str | None) -> bool:
        """Return True only when ``ticker`` is confirmed to have no SEC registration / CIK."""
        raw = str(ticker or "").strip().upper()
        if not raw:
            return False
        if _A_SHARE_RE.fullmatch(raw):
            return True
        if raw in self.confirmed_non_sec:
            return True
        for cand in _hk_candidates(raw):
            if cand in self.confirmed_non_sec:
                return True
        if raw.startswith(("KR:", "KS:", "KQ:")):
            code = raw.split(":", 1)[1].strip()
            if f"{code}.KS" in self.confirmed_non_sec or f"{code}.KQ" in self.confirmed_non_sec:
                return True
        return False

    def classify_ticker(self, ticker: str | None) -> tuple[str, str | None, str | None]:
        """Classify ``ticker`` into ``direct`` / ``mapped`` / ``confirmed_non_sec`` / ``unmapped_non_us``."""
        raw = str(ticker or "").strip()
        if not raw:
            return ("direct", raw, None)
        mapped = self.resolve_alias(raw)
        market_label = self.detect_non_sec_market(raw)
        if mapped is not None:
            return ("mapped", mapped, market_label)
        if market_label is not None:
            if self.is_confirmed_non_sec(raw):
                return ("confirmed_non_sec", None, market_label)
            return ("unmapped_non_us", None, market_label)
        return ("direct", raw, None)


def _find_default_map_path() -> Path | None:
    if DEFAULT_SEC_ISSUER_MAP_PATH.exists():
        return DEFAULT_SEC_ISSUER_MAP_PATH
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "plugins" / "dalton_sec" / "sec_issuer_map.json"
        if candidate.exists():
            return candidate
    return None


def load_sec_issuer_map_data(map_path: Path | str | None = None) -> dict[str, Any] | None:
    """Load ``sec_issuer_map.json``. Returns ``None`` only when the file does not exist."""
    target = Path(map_path) if map_path is not None else _find_default_map_path()
    if target is None:
        return None
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return json.loads(raw)


def _build_sec_issuer_map(data: dict[str, Any]) -> SecIssuerMap:
    return SecIssuerMap(
        dual_listed={
            str(k).upper(): str(v).upper()
            for k, v in (data.get("dual_listed_sec_issuer_map") or {}).items()
        },
        confirmed_non_sec=frozenset(
            str(item).upper() for item in (data.get("confirmed_non_sec_issuers") or ())
        ),
        non_sec_market_patterns=tuple(
            (re.compile(str(pat), re.IGNORECASE), str(label))
            for pat, label in (data.get("non_sec_market_patterns") or ())
        ),
    )


_DEFAULT_MAP_CACHE: tuple[bool, SecIssuerMap | None] = (False, None)


def load_sec_issuer_map(map_path: Path | str | None = None) -> SecIssuerMap | None:
    """Load and parse ``sec_issuer_map.json``; returns ``None`` only when the file is missing."""
    global _DEFAULT_MAP_CACHE
    if map_path is not None:
        data = load_sec_issuer_map_data(map_path)
        return _build_sec_issuer_map(data) if data is not None else None
    loaded, cached = _DEFAULT_MAP_CACHE
    if not loaded:
        data = load_sec_issuer_map_data()
        cached = _build_sec_issuer_map(data) if data is not None else None
        _DEFAULT_MAP_CACHE = (True, cached)
    return cached


def resolve_sec_issuer_alias(
    ticker: str | None,
    *,
    map_path: Path | str | None = None,
) -> str | None:
    """Resolve a known dual-listed / ADR ticker to its US SEC ticker."""
    issuer_map = load_sec_issuer_map(map_path)
    if issuer_map is None:
        return None
    return issuer_map.resolve_alias(ticker)


def classify_sec_ticker(
    ticker: str | None,
    *,
    map_path: Path | str | None = None,
) -> tuple[str, str | None, str | None]:
    """Classify ``ticker`` into ``direct`` / ``mapped`` / ``confirmed_non_sec`` / ``unmapped_non_us``."""
    raw = str(ticker or "").strip()
    if not raw:
        return ("direct", raw, None)
    issuer_map = load_sec_issuer_map(map_path)
    if issuer_map is None:
        return ("direct", raw, None)
    return issuer_map.classify_ticker(raw)
