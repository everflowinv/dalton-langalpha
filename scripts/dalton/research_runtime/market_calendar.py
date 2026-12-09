"""Shared NYSE & CN A-share trading-day helpers.

Single source of truth reused by both `scripts/dalton/researchdata_bridge.py`
and `scripts/dalton/research_runtime/host_connectors/market_regime.py` so
holiday handling and A-share T-1 calculations match identically.
NYSE helpers stay pure stdlib; CN A-share helpers delegate to
`src.dalton.market_calendar`.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
import sys
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_market_calendar() -> Any:
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    from src.dalton import market_calendar as mod

    return mod


def _easter_sunday(year: int) -> date:
    """Compute Easter Sunday for a given Gregorian year (Anonymous Gregorian algorithm)."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """Return the n-th (1-based) occurrence of weekday (0=Mon..6=Sun) in (year, month)."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    """Return the last occurrence of weekday (0=Mon..6=Sun) in (year, month)."""
    next_first = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last_day = next_first - timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


def _observed(d: date, allow_prior_year: bool = False) -> date | None:
    """NYSE weekend observance rule: Saturday -> Friday, Sunday -> Monday."""
    if d.weekday() == 5:
        obs = d - timedelta(days=1)
        if obs.year < d.year and not allow_prior_year:
            return None
        return obs
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def us_nyse_holidays(year: int) -> set[date]:
    """Return the set of NYSE full-day holidays for `year` using stdlib."""
    holidays: set[date] = set()
    nyd = _observed(date(year, 1, 1), allow_prior_year=False)
    if nyd:
        holidays.add(nyd)
    if year >= 1998:
        holidays.add(_nth_weekday(year, 1, 0, 3))
    holidays.add(_nth_weekday(year, 2, 0, 3))
    holidays.add(_easter_sunday(year) - timedelta(days=2))
    holidays.add(_last_weekday(year, 5, 0))
    if year >= 2022:
        jt = _observed(date(year, 6, 19))
        if jt:
            holidays.add(jt)
    ind = _observed(date(year, 7, 4))
    if ind:
        holidays.add(ind)
    holidays.add(_nth_weekday(year, 9, 0, 1))
    holidays.add(_nth_weekday(year, 11, 3, 4))
    xmas = _observed(date(year, 12, 25))
    if xmas:
        holidays.add(xmas)
    return holidays


def is_us_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in us_nyse_holidays(d.year)


def is_cn_trading_day(d: date) -> bool:
    return bool(_load_market_calendar().is_market_trading_day("cn", d))


def latest_us_trading_day(ref_date: date) -> date:
    """Return `ref_date` if it is an NYSE trading day, otherwise step back to the most recent NYSE trading day."""
    d = ref_date
    while not is_us_trading_day(d):
        d -= timedelta(days=1)
    return d


def latest_cn_trading_day(ref_date: date) -> date:
    """Return `ref_date` if it is an A-share trading day, otherwise step back to the most recent one."""
    cal = _load_market_calendar()
    if cal.is_market_trading_day("cn", ref_date):
        return ref_date
    prev = cal.previous_market_trading_day("cn", ref_date)
    if prev is None:
        raise ValueError(f"No CN trading day found on or before {ref_date.isoformat()}")
    return prev


def prev_cn_trading_day(ref_date: date, steps: int = 1) -> date:
    """Return `steps` A-share trading days before `latest_cn_trading_day(ref_date)`."""
    cal = _load_market_calendar()
    d = latest_cn_trading_day(ref_date)
    for _ in range(max(0, steps)):
        prev = cal.previous_market_trading_day("cn", d)
        if prev is None:
            raise ValueError(f"No CN trading day found before {d.isoformat()}")
        d = prev
    return d


__all__ = [
    "_easter_sunday",
    "_last_weekday",
    "_nth_weekday",
    "_observed",
    "is_cn_trading_day",
    "is_us_trading_day",
    "latest_cn_trading_day",
    "latest_us_trading_day",
    "prev_cn_trading_day",
    "us_nyse_holidays",
]
