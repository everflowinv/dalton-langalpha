"""Shared market trading-day calendar with supplemental holiday overrides.

Single entry point for reading ``market_holidays.json`` (overridable via
``DALTON_MONITOR_HOLIDAYS_PATH``) and resolving exchange trading days where
configured closures override the upstream exchange calendar.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

MarketKind = Literal["cn", "hk", "us"]

EXTRA_HOLIDAYS_PATH = (
    Path(__file__).resolve().parents[2] / "scripts" / "dalton" / "monitor_feeds" / "market_holidays.json"
)
_EXTRA_HOLIDAYS_CACHE: dict[str, tuple[int, dict[str, dict[str, str]]]] = {}

_CALENDAR_ID_TO_MARKET: dict[str, MarketKind] = {
    "XSHG": "cn",
    "XSHE": "cn",
    "BJSE": "cn",
    "XHKG": "hk",
    "XNYS": "us",
    "XNAS": "us",
}


class CalendarLookupError(RuntimeError):
    """Raised when exchange calendar lookup fails instead of silently falling back."""


def _load_json_safe(path: Path, default: Any = None) -> Any:
    try:
        if not path.is_file():
            return default
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def load_extra_holidays(path: str | Path | None = None) -> dict[str, dict[str, str]]:
    """Load configurable per-market temporary closure overrides from JSON.

    Each market entry accepts either a list of ``YYYY-MM-DD`` date strings or a
    mapping of ``{"YYYY-MM-DD": "reason"}``.
    """
    env_override = os.environ.get("DALTON_MONITOR_HOLIDAYS_PATH", "").strip()
    target = (
        Path(path).expanduser()
        if path is not None and str(path).strip()
        else (Path(env_override).expanduser() if env_override else EXTRA_HOLIDAYS_PATH)
    )
    key = str(target)
    try:
        st = target.stat()
    except OSError:
        _EXTRA_HOLIDAYS_CACHE.pop(key, None)
        return {"cn": {}, "hk": {}, "us": {}}

    cached = _EXTRA_HOLIDAYS_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns:
        return cached[1]

    raw = _load_json_safe(target, {})
    parsed: dict[str, dict[str, str]] = {"cn": {}, "hk": {}, "us": {}}
    if isinstance(raw, dict):
        for mk in ("cn", "hk", "us"):
            val = raw.get(mk)
            if isinstance(val, list):
                for item in val:
                    ds = str(item).strip()[:10]
                    if ds:
                        parsed[mk][ds] = ""
            elif isinstance(val, dict):
                for d_k, reason_v in val.items():
                    ds = str(d_k).strip()[:10]
                    if ds:
                        parsed[mk][ds] = str(reason_v or "").strip()
    _EXTRA_HOLIDAYS_CACHE[key] = (st.st_mtime_ns, parsed)
    return parsed


def is_extra_holiday(
    market: MarketKind,
    day: date | str,
    *,
    path: str | Path | None = None,
) -> bool:
    """Return True iff ``day`` is listed as a supplemental holiday for ``market``."""
    _calendar_name(market)
    day_str = day.isoformat() if isinstance(day, date) else str(day).strip()[:10]
    extra = load_extra_holidays(path).get(market) or {}
    return day_str in extra


def _calendar_name(market: MarketKind) -> str:
    if market == "cn":
        return "XSHG"
    if market == "hk":
        return "XHKG"
    if market == "us":
        return "XNYS"
    raise ValueError(f"Unsupported market: {market!r}")


def market_for_calendar_id(calendar_id: str | None) -> MarketKind | None:
    """Map an exchange MIC or calendar ID to ``'cn' | 'hk' | 'us'``, or ``None``."""
    key = str(calendar_id or "").strip().upper()
    return _CALENDAR_ID_TO_MARKET.get(key)


def _is_calendar_out_of_bounds(exc: Exception) -> bool:
    if type(exc).__name__ == "DateOutOfBounds":
        return True
    try:
        from exchange_calendars.errors import DateOutOfBounds

        return isinstance(exc, DateOutOfBounds)
    except Exception:
        return False


@lru_cache(maxsize=6)
def _get_exchange_calendar(cal_name: str):
    import exchange_calendars as xcals

    return xcals.get_calendar(cal_name)


def inspect_trading_day(
    market: MarketKind,
    day: date,
    *,
    get_exchange_calendar: Callable[[str], Any] | None = None,
    holidays_path: str | Path | None = None,
) -> tuple[bool, str, str | None]:
    """Return ``(is_trading, session_source, session_note)`` merging extra holidays & OOB fallback.

    - Configured temporary closures in ``market_holidays.json`` override exchange calendars.
    - When ``exchange_calendars`` raises ``DateOutOfBounds`` (e.g. XSHG queried for 2027),
      fall back to weekday-as-trading-day and report ``session_source="weekday_fallback"``
      with a human-readable note instead of raising.
    - Other calendar failures still raise ``CalendarLookupError``.
    """
    cal_name = _calendar_name(market)
    day_str = day.isoformat()
    extra = load_extra_holidays(holidays_path).get(market) or {}
    if day_str in extra:
        note = extra[day_str] or f"休市补充表标注 {day_str} 休市"
        return False, "holiday_override", note
    cal_getter = get_exchange_calendar or _get_exchange_calendar
    try:
        cal = cal_getter(cal_name)
        return bool(cal.is_session(day_str)), "calendar", None
    except Exception as exc:
        if _is_calendar_out_of_bounds(exc):
            note = f"交易日历 {cal_name} 未覆盖 {day_str}，按工作日兜底"
            logger.warning("%s (%s)", note, exc)
            return day.weekday() < 5, "weekday_fallback", note
        logger.error("交易所日历 %s 查询交易日 %s 失败: %s", cal_name, day_str, exc)
        raise CalendarLookupError(f"交易所日历 {cal_name} 查询 {day_str} 失败: {exc}") from exc


def is_trading_day(market: MarketKind, day: date) -> bool:
    """Return True if ``day`` is an exchange trading session (falls back to weekday on OOB)."""
    is_td, _src, _note = inspect_trading_day(market, day)
    return is_td


def is_market_trading_day(
    market: MarketKind,
    day: date,
    *,
    calendar: Any | None = None,
    holidays_path: str | Path | None = None,
) -> bool:
    """Return True iff ``day`` is a trading day for ``market``.

    Supplemental closures in ``market_holidays.json`` take precedence;
    otherwise delegates to upstream ``market_protocol.calendars``.
    """
    cal_name = _calendar_name(market)
    extra = load_extra_holidays(holidays_path).get(market) or {}
    if day.isoformat() in extra:
        return False
    if calendar is None:
        from market_protocol.calendars import get_calendar

        calendar = get_calendar(cal_name)
    return bool(calendar.is_trading_day(day))


def previous_market_trading_day(
    market: MarketKind,
    day: date,
    *,
    calendar: Any | None = None,
    holidays_path: str | Path | None = None,
    max_lookback_days: int = 30,
) -> date | None:
    """Return the latest trading day strictly before ``day``.

    Supplemental closures in ``market_holidays.json`` take precedence;
    otherwise delegates to upstream ``market_protocol.calendars``.
    """
    cal_name = _calendar_name(market)
    if calendar is None:
        from market_protocol.calendars import get_calendar

        calendar = get_calendar(cal_name)
    cursor = day - timedelta(days=1)
    for _ in range(max_lookback_days):
        if is_market_trading_day(
            market,
            cursor,
            calendar=calendar,
            holidays_path=holidays_path,
        ):
            return cursor
        cursor -= timedelta(days=1)
    return None
