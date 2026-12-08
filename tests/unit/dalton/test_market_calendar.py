"""Unit tests for unified CN/HK trading-day calendar and supplemental holiday overrides."""

from __future__ import annotations

from datetime import date, datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import create_autospec
from zoneinfo import ZoneInfo

import pytest

from market_protocol.calendars import get_calendar
from scripts.dalton.monitor_feeds import common as feeds_common
from src.dalton import market_calendar
from src.dalton.autonomy import price_trigger
from src.dalton.watchlist import indicators
from src.server.models.automation import MarketType

CN_TZ = ZoneInfo("Asia/Shanghai")
HK_TZ = ZoneInfo("Asia/Hong_Kong")
US_TZ = ZoneInfo("America/New_York")


def test_2027_new_year_and_spring_festival_cn_and_hk_trading_days() -> None:
    """2027-01-01 CN closed, 2027-01-04 CN open, 2027-02-08..02-12 CN closed (Spring Festival), 2027-02-15 CN open,
    HK matching upstream XHKG calendar across the same dates."""
    # New Year's Day 2027-01-01 (Friday) and first trading day 2027-01-04 (Monday)
    assert market_calendar.is_market_trading_day("cn", date(2027, 1, 1)) is False
    assert market_calendar.is_market_trading_day("cn", date(2027, 1, 4)) is True
    assert market_calendar.is_market_trading_day("hk", date(2027, 1, 1)) is False
    assert market_calendar.is_market_trading_day("hk", date(2027, 1, 4)) is True

    # Spring Festival week 2027-02-08 (Mon) .. 2027-02-12 (Fri)
    cn_expected = {
        date(2027, 2, 8): False,
        date(2027, 2, 9): False,
        date(2027, 2, 10): False,
        date(2027, 2, 11): False,
        date(2027, 2, 12): False,
        date(2027, 2, 15): True,
    }
    hk_cal = get_calendar("XHKG")
    for d, expected_cn in cn_expected.items():
        assert market_calendar.is_market_trading_day("cn", d) is expected_cn, d.isoformat()
        expected_hk = hk_cal.is_trading_day(d)
        assert market_calendar.is_market_trading_day("hk", d) is expected_hk, d.isoformat()

    # HK specific check: Feb 8-9 closed, Feb 10-12 open
    assert market_calendar.is_market_trading_day("hk", date(2027, 2, 8)) is False
    assert market_calendar.is_market_trading_day("hk", date(2027, 2, 9)) is False
    assert market_calendar.is_market_trading_day("hk", date(2027, 2, 10)) is True
    assert market_calendar.is_market_trading_day("hk", date(2027, 2, 11)) is True
    assert market_calendar.is_market_trading_day("hk", date(2027, 2, 12)) is True

    # Previous trading day skips supplemental closures
    assert market_calendar.previous_market_trading_day("cn", date(2027, 1, 4)) == date(2026, 12, 31)
    assert market_calendar.previous_market_trading_day("cn", date(2027, 2, 12)) == date(2027, 2, 4)
    assert market_calendar.previous_market_trading_day("hk", date(2027, 2, 10)) == date(2027, 2, 5)
    assert market_calendar.previous_market_trading_day("hk", date(2023, 9, 4)) == date(2023, 8, 31)


def test_price_trigger_cn_hk_2027_holidays_and_us_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """price_trigger uses supplemental holidays for CN/HK while leaving US unchanged."""
    # 1) 2027-01-01 10:00 local: CN & HK both closed (no regular session)
    cn_ny = datetime(2027, 1, 1, 10, 0, tzinfo=CN_TZ)
    hk_ny = datetime(2027, 1, 1, 10, 0, tzinfo=HK_TZ)
    assert price_trigger.trading_session_date("600001.SS", MarketType.STOCK, cn_ny) is None
    assert price_trigger.trading_session_date("000001.SZ", MarketType.STOCK, cn_ny) is None
    assert price_trigger._hk_cn_session_info("600001.SS", MarketType.STOCK, cn_ny) is None
    assert price_trigger.trading_session_date("0001.HK", MarketType.STOCK, hk_ny) is None
    assert price_trigger._hk_cn_session_info("0001.HK", MarketType.STOCK, hk_ny) is None

    # 2) 2027-01-04 10:00 local: CN & HK open, previous session is 2026-12-31 (not 2027-01-01!)
    cn_jan4 = datetime(2027, 1, 4, 10, 0, tzinfo=CN_TZ)
    hk_jan4 = datetime(2027, 1, 4, 10, 0, tzinfo=HK_TZ)
    assert price_trigger.trading_session_date("600001.SS", MarketType.STOCK, cn_jan4) == "2027-01-04"
    cn_info_jan4 = price_trigger._hk_cn_session_info("600001.SS", MarketType.STOCK, cn_jan4)
    assert cn_info_jan4 is not None
    assert cn_info_jan4[0] == "2027-01-04"
    assert cn_info_jan4[1] == "2026-12-31"

    assert price_trigger.trading_session_date("0001.HK", MarketType.STOCK, hk_jan4) == "2027-01-04"
    hk_info_jan4 = price_trigger._hk_cn_session_info("0001.HK", MarketType.STOCK, hk_jan4)
    assert hk_info_jan4 is not None
    assert hk_info_jan4[0] == "2027-01-04"
    assert hk_info_jan4[1] == "2026-12-31"

    # 3) Spring Festival week 2027-02-08 .. 2027-02-12
    for day_num in (8, 9, 10, 11, 12):
        dt_cn = datetime(2027, 2, day_num, 10, 0, tzinfo=CN_TZ)
        assert price_trigger.trading_session_date("600001.SS", MarketType.STOCK, dt_cn) is None
        assert price_trigger._hk_cn_session_info("600001.SS", MarketType.STOCK, dt_cn) is None

    cn_feb15 = datetime(2027, 2, 15, 10, 0, tzinfo=CN_TZ)
    assert price_trigger.trading_session_date("600001.SS", MarketType.STOCK, cn_feb15) == "2027-02-15"
    cn_info_feb15 = price_trigger._hk_cn_session_info("600001.SS", MarketType.STOCK, cn_feb15)
    assert cn_info_feb15 is not None
    assert cn_info_feb15[0] == "2027-02-15"
    assert cn_info_feb15[1] == "2027-02-04"

    for day_num in (8, 9):
        dt_hk = datetime(2027, 2, day_num, 10, 0, tzinfo=HK_TZ)
        assert price_trigger.trading_session_date("0001.HK", MarketType.STOCK, dt_hk) is None
        assert price_trigger._hk_cn_session_info("0001.HK", MarketType.STOCK, dt_hk) is None

    for day_num, expected_prev in ((10, "2027-02-05"), (11, "2027-02-10"), (12, "2027-02-11")):
        dt_hk = datetime(2027, 2, day_num, 10, 0, tzinfo=HK_TZ)
        expected_today = f"2027-02-{day_num:02d}"
        assert price_trigger.trading_session_date("0001.HK", MarketType.STOCK, dt_hk) == expected_today
        hk_info = price_trigger._hk_cn_session_info("0001.HK", MarketType.STOCK, dt_hk)
        assert hk_info is not None
        assert hk_info[0] == expected_today
        assert hk_info[1] == expected_prev

    # 4) HK temporary closure override (Typhoon Saola 2023-09-01)
    hk_typhoon = datetime(2023, 9, 1, 10, 0, tzinfo=HK_TZ)
    assert price_trigger.trading_session_date("0001.HK", MarketType.STOCK, hk_typhoon) is None
    assert price_trigger._hk_cn_session_info("0001.HK", MarketType.STOCK, hk_typhoon) is None

    # 5) US behavior stays strictly on upstream calendar, unaffected by supplemental US overrides
    custom_holidays = tmp_path / "custom_holidays.json"
    custom_holidays.write_text(
        json.dumps({"cn": {}, "hk": {}, "us": {"2027-01-04": "synthetic override"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("DALTON_MONITOR_HOLIDAYS_PATH", str(custom_holidays))
    us_jan4 = datetime(2027, 1, 4, 11, 0, tzinfo=US_TZ)
    assert price_trigger.trading_session_date("SPY", MarketType.STOCK, us_jan4) == "2027-01-04"
    us_ny = datetime(2027, 1, 1, 11, 0, tzinfo=US_TZ)
    assert price_trigger.trading_session_date("SPY", MarketType.STOCK, us_ny) is None


def test_indicators_cn_hk_2027_holidays_and_us_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """indicators._is_exchange_trading_day uses supplemental holidays for CN/HK, leaves US unchanged."""
    for sym in ("600001.SS", "600001.SH", "000001.SZ", "920001.BJ"):
        assert indicators._is_exchange_trading_day(date(2027, 1, 1), sym) is False
        assert indicators._is_exchange_trading_day(date(2027, 1, 4), sym) is True
        assert indicators._is_exchange_trading_day(date(2027, 2, 8), sym) is False
        assert indicators._is_exchange_trading_day(date(2027, 2, 9), sym) is False
        assert indicators._is_exchange_trading_day(date(2027, 2, 10), sym) is False
        assert indicators._is_exchange_trading_day(date(2027, 2, 11), sym) is False
        assert indicators._is_exchange_trading_day(date(2027, 2, 12), sym) is False
        assert indicators._is_exchange_trading_day(date(2027, 2, 15), sym) is True

    # HK: 2027-01-01 closed, 2027-01-04 open, Feb 8-9 closed, Feb 10-12 open, Typhoon Saola closed
    assert indicators._is_exchange_trading_day(date(2027, 1, 1), "0001.HK") is False
    assert indicators._is_exchange_trading_day(date(2027, 1, 4), "0001.HK") is True
    assert indicators._is_exchange_trading_day(date(2027, 2, 8), "0001.HK") is False
    assert indicators._is_exchange_trading_day(date(2027, 2, 9), "0001.HK") is False
    assert indicators._is_exchange_trading_day(date(2027, 2, 10), "0001.HK") is True
    assert indicators._is_exchange_trading_day(date(2027, 2, 11), "0001.HK") is True
    assert indicators._is_exchange_trading_day(date(2027, 2, 12), "0001.HK") is True
    assert indicators._is_exchange_trading_day(date(2023, 9, 1), "0001.HK") is False

    # compute_symbol_metrics must not append a phantom bar on CN 2027-01-01
    cn_bars = [
        {"date": "2026-12-30", "close": 100.0, "high": 101.0, "low": 99.0, "volume": 1000},
        {"date": "2026-12-31", "close": 110.0, "high": 111.0, "low": 109.0, "volume": 1000},
    ]
    out_ny = indicators.compute_symbol_metrics(
        cn_bars,
        symbol="600001.SS",
        latest_price=110.0,
        quote_timestamp="2027-01-01T02:00:00Z",  # 2027-01-01 10:00 CST (holiday)
        now_utc=datetime(2027, 1, 1, 2, 0, tzinfo=timezone.utc),
    )
    # Without a phantom 2027-01-01 bar, 1D change remains (110 - 100)/100 = +10.0%
    assert out_ny["chg_1d"] == 10.0

    # US remains strictly on upstream calendar even when supplemental US overrides are set
    custom_holidays = tmp_path / "custom_holidays.json"
    custom_holidays.write_text(
        json.dumps({"cn": {}, "hk": {}, "us": {"2027-01-04": "synthetic override"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("DALTON_MONITOR_HOLIDAYS_PATH", str(custom_holidays))
    assert indicators._is_exchange_trading_day(date(2027, 1, 4), "SPY") is True
    assert indicators._is_exchange_trading_day(date(2027, 1, 1), "SPY") is False


def test_monitor_feeds_common_preserves_original_behavior_and_error_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """monitor_feeds.common keeps exact signatures, results, env override, and CalendarLookupError."""
    assert feeds_common.EXTRA_HOLIDAYS_PATH == market_calendar.EXTRA_HOLIDAYS_PATH
    assert feeds_common.EXTRA_HOLIDAYS_PATH.is_file()
    assert feeds_common.CalendarLookupError is market_calendar.CalendarLookupError

    # 2027-01-01, 2027-01-04, Spring Festival week, HK calendar parity
    assert feeds_common.inspect_trading_day("cn", date(2027, 1, 1))[:2] == (False, "holiday_override")
    is_td_jan4, src_jan4, note_jan4 = feeds_common.inspect_trading_day("cn", date(2027, 1, 4))
    assert (is_td_jan4, src_jan4) == (True, "weekday_fallback")
    assert note_jan4 is not None and "兜底" in note_jan4

    assert [feeds_common.is_trading_day("cn", date(2027, 2, d)) for d in range(8, 13)] == [
        False,
        False,
        False,
        False,
        False,
    ]
    assert [feeds_common.is_trading_day("hk", date(2027, 2, d)) for d in range(8, 13)] == [
        False,
        False,
        True,
        True,
        True,
    ]
    assert feeds_common.previous_trading_day("cn", date(2027, 1, 4)) == date(2026, 12, 31)
    assert feeds_common.is_trading_day("hk", date(2023, 9, 1)) is False
    assert feeds_common.trading_days_between("hk", "2023-08-31", "2023-09-04") == 1

    # Custom list-format holidays file via path argument
    list_file = tmp_path / "list_holidays.json"
    list_file.write_text(json.dumps({"cn": ["2026-11-16"], "hk": [], "us": []}), encoding="utf-8")
    loaded = feeds_common.load_extra_holidays(list_file)
    assert loaded["cn"] == {"2026-11-16": ""}

    # Underlying calendar failure raises CalendarLookupError (test double via create_autospec)
    orig_get_cal = feeds_common._get_exchange_calendar
    real_cal = orig_get_cal("XSHG")
    broken_cal = SimpleNamespace(
        is_session=create_autospec(real_cal.is_session, side_effect=RuntimeError("boom")),
    )
    monkeypatch.setattr(
        feeds_common,
        "_get_exchange_calendar",
        create_autospec(orig_get_cal, return_value=broken_cal),
    )
    with pytest.raises(feeds_common.CalendarLookupError):
        feeds_common.is_trading_day("cn", date(2026, 11, 16))
