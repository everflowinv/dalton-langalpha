"""B1: date-aware previous-close validation on the yfinance snapshot path.

Locks the 2525.HK regression (2026-10): Yahoo froze the daily tail flat at
zero volume and yfinance's ``regularMarketPreviousClose`` rode that tail, so
the quote showed a stale −16.61%. The previous close must come from the last
valid session (traded volume) before the quote's own trading date, a conflict
with fast_info must surface as unknown (never as a wrong percent), and a
missing previous close must never be reported as a 0.0% day.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import create_autospec, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
import yfinance as yf

from src.data_client.yfinance.data_source import (
    _fetch_single_snapshot,
)
from src.data_client.yfinance.financial_source import (
    YFinanceFinancialSource,
    _get_realtime_quote,
)
from src.data_client.yfinance.yahoo import (
    regular_previous_close,
    validated_previous_close,
)


@pytest.fixture(autouse=True)
def _isolated_prev_close_daily_cache():
    """The snapshot path memoizes daily bars per (symbol, trading date); these
    tests stub different frames for the same symbol and must not share them."""
    from src.data_client.yfinance import yahoo as _ds

    _ds._clear_prev_close_daily_cache()
    yield
    _ds._clear_prev_close_daily_cache()


def _frozen_hk_rows() -> list[tuple[str, float, float]]:
    # The exported 2525.HK history: a real close 10/12, Yahoo's frozen fill
    # 10/13–10/23 (flat 15.47, zero volume), then the resumed session 10/26.
    rows = [("2026-10-08", 15.6, 2_000_000), ("2026-10-09", 15.5, 1_800_000),
            ("2026-10-12", 15.47, 2_400_000)]
    rows += [("2026-10-13", 15.47, 0.0), ("2026-10-16", 15.47, 0.0),
             ("2026-10-19", 15.47, 0.0), ("2026-10-20", 15.47, 0.0),
             ("2026-10-21", 15.47, 0.0), ("2026-10-22", 15.47, 0.0),
             ("2026-10-23", 15.47, 0.0)]
    rows.append(("2026-10-26", 13.57, 48_924_388))
    return rows


def test_frozen_tail_conflict_returns_unknown():
    # 10/27 quote; the last valid session before it closed 13.57, while the
    # fast_info number still rides the frozen 15.47 — neither is trusted.
    prev = validated_previous_close(15.47, _frozen_hk_rows(), "2026-10-27")
    assert prev is None


def test_agreeing_fast_info_value_is_kept():
    prev = validated_previous_close(13.57, _frozen_hk_rows(), "2026-10-27")
    # 13.57 vs daily 13.57: confirmed.
    assert prev == 13.57


def test_resumption_day_previous_close_is_unknown():
    """On the resumed session itself the previous close is unknown, not 10/12's.

    2525.HK resumed 2026-10-26 after a multi-session suspension. Yahoo filled
    the suspended sessions with flat zero-volume bars; the last bar that
    actually traded (10/12, 15.47) matched fast_info's previous close, so the
    pre-B5 code adopted it and quoted a phoney −12.28% day (the real move was
    ~+8.6% — the exchange's resumption reference was not the pre-suspension
    close). Zero-volume fills between the last traded bar and the quote date
    mean sessions in between were never fetched, so no bar can stand as the
    previous session's close. This assertion changed from `== 15.47` to `is
    None` because the old one locked the wrong behavior, not to fit new code;
    the normal-day and next-day cases above keep their original expectations.
    """
    prev = validated_previous_close(15.47, _frozen_hk_rows(), "2026-10-26")
    assert prev is None


def test_missing_fast_info_prev_uses_daily_valid_row():
    prev = validated_previous_close(None, _frozen_hk_rows(), "2026-10-27")
    assert prev == 13.57


def test_all_frozen_before_quote_is_unknown():
    # A window whose every row is a zero-volume fill leaves no valid previous
    # session — but the same shape is an index's or FX pair's honest window
    # (they carry no volume at all), so the date-adjacent row stands and the
    # fast_info agreement decides; a genuine conflict is what returns None.
    rows = [("2026-10-19", 15.47, 0.0), ("2026-10-20", 15.47, 0.0)]
    assert validated_previous_close(15.47, rows, "2026-10-21") == 15.47
    assert validated_previous_close(16.10, rows, "2026-10-21") is None


def test_volumeless_instrument_uses_date_adjacent_row():
    # Indexes carry no volume anywhere in the window; the bar before the
    # quote's date is its previous session, not a "frozen" fill.
    rows = [("2026-10-24", 5_801.0, 0.0), ("2026-10-27", 5_822.0, 0.0)]
    prev = validated_previous_close(5_801.0, rows, "2026-10-27")
    assert prev == 5_801.0


@pytest.mark.parametrize("quote_type", ["EQUITY", "ETF"])
def test_equity_like_long_suspension_all_zero_volume_returns_unknown(quote_type: str):
    # Long suspension: the whole 1mo window is zero-volume fill rows. For
    # EQUITY/ETF that is not a volumeless instrument — no real trade means
    # no previous close, even when fast_info agrees with the fill price.
    rows = [("2026-09-21", 15.47, 0.0), ("2026-10-20", 15.47, 0.0)]
    assert validated_previous_close(15.47, rows, "2026-10-21", quote_type=quote_type) is None
    assert validated_previous_close(None, rows, "2026-10-21", quote_type=quote_type) is None


@pytest.mark.parametrize("quote_type", ["EQUITY", "ETF"])
def test_equity_like_with_real_trades_unchanged(quote_type: str):
    assert validated_previous_close(13.57, _frozen_hk_rows(), "2026-10-27", quote_type=quote_type) == 13.57
    assert validated_previous_close(15.47, _frozen_hk_rows(), "2026-10-27", quote_type=quote_type) is None
    assert validated_previous_close(15.47, _frozen_hk_rows(), "2026-10-26", quote_type=quote_type) is None


@pytest.mark.parametrize("quote_type", ["INDEX", "CURRENCY"])
def test_volumeless_types_keep_existing_logic(quote_type: str):
    rows = [("2026-10-19", 15.47, 0.0), ("2026-10-20", 15.47, 0.0)]
    assert validated_previous_close(15.47, rows, "2026-10-21", quote_type=quote_type) == 15.47
    assert validated_previous_close(16.10, rows, "2026-10-21", quote_type=quote_type) is None


def test_unknown_quote_type_keeps_existing_logic():
    rows = [("2026-10-19", 15.47, 0.0), ("2026-10-20", 15.47, 0.0)]
    assert validated_previous_close(15.47, rows, "2026-10-21", quote_type=None) == 15.47
    assert validated_previous_close(15.47, rows, "2026-10-21") == 15.47


def test_recent_daily_rows_cached_concurrent_eviction_no_runtime_error():
    # More distinct keys than the 256-entry cap, from many threads at once:
    # eviction must not raise RuntimeError: dictionary changed size.
    import threading

    from src.data_client.yfinance import yahoo as yahoo_mod

    rows = [("2026-10-27", 12.90, 30_000_000.0)]
    fake_fetch = create_autospec(
        yahoo_mod._recent_daily_rows, side_effect=lambda ticker: list(rows)
    )
    ticker = create_autospec(yf.Ticker, instance=True)
    barrier = threading.Barrier(16)
    errors: list[BaseException] = []

    def _call(offset: int) -> None:
        try:
            barrier.wait(timeout=10)
            for i in range(24):
                result = yahoo_mod._recent_daily_rows_cached(
                    f"SYM{offset * 24 + i}", "2026-10-27", ticker
                )
                assert result == rows
        except BaseException as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(exc)

    with patch.object(yahoo_mod, "_recent_daily_rows", new=fake_fetch):
        threads = [threading.Thread(target=_call, args=(n,)) for n in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
    assert not any(t.is_alive() for t in threads)
    assert errors == []
    assert len(yahoo_mod._daily_rows_cache) <= yahoo_mod._DAILY_ROWS_CACHE_MAX


def test_unavailable_history_returns_unknown():
    # Round-2 fix: with no daily bars to cross-check against, the fast_info
    # number is exactly the unverified tail that once read −16.61% — the
    # previous close and the change come back unknown, never unconfirmed.
    assert validated_previous_close(340.28, None, "2026-10-27") is None


def _history_frame(rows: list[tuple[str, float, float]]) -> pd.DataFrame:
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d, _, _ in rows])
    closes = [c for _, c, _ in rows]
    volumes = [v for _, _, v in rows]
    return pd.DataFrame(
        {"Open": closes, "High": closes, "Low": closes, "Close": closes,
         "Volume": volumes},
        index=idx,
    )


def _stub_ticker(rows_1mo: list[tuple[str, float, float]] | None,
                 fast_info: dict[str, object],
                 regular_market_time: int | None = 1793088499,
                 info: dict[str, object] | None = None,
                 quote_type: str | None = None) -> object:
    # 1793088499 = 2026-10-27 16:08:19 HKT, the exported quote's print time.
    ticker = create_autospec(yf.Ticker, instance=True)
    fast_info = dict(fast_info)
    if quote_type is not None:
        fast_info["quoteType"] = quote_type
    ticker.fast_info = fast_info
    merged_info = dict(info) if info is not None else {"longName": "Test Corp"}
    if quote_type is not None:
        merged_info["quoteType"] = quote_type
    if "marketCap" in fast_info and "marketCap" not in merged_info:
        merged_info["marketCap"] = fast_info["marketCap"]
    ticker.info = merged_info
    last_price = fast_info.get("lastPrice")
    raw_prev = regular_previous_close(fast_info)
    meta: dict[str, object] = {"exchangeTimezoneName": "Asia/Hong_Kong"}
    if quote_type is not None:
        meta["instrumentType"] = quote_type
    if regular_market_time is not None:
        meta["regularMarketTime"] = regular_market_time
    if last_price is not None:
        meta["regularMarketPrice"] = last_price
    if raw_prev is not None:
        meta["chartPreviousClose"] = raw_prev
    ticker.history_metadata = meta

    def _history_for_period(*_args: object, **kwargs: object) -> pd.DataFrame:
        if not rows_1mo:
            return pd.DataFrame()
        period = kwargs.get("period")
        if period == "1d":
            return _history_frame(rows_1mo[-1:])
        if period == "5d":
            return _history_frame(rows_1mo[-5:])
        return _history_frame(rows_1mo)

    ticker.history.side_effect = _history_for_period
    return ticker


def test_fetch_single_snapshot_reports_unknown_on_frozen_conflict():
    # 2026-10-27 16:08 HKT print (1780099700 ≈ 08:08 UTC) at 12.90 while the
    # stale previous close still says 15.47 → the −16.61% must not be shown.
    ticker = _stub_ticker(
        _frozen_hk_rows()[:-1],
        fast_info={
            "lastPrice": 12.90,
            "regularMarketPreviousClose": 15.47,
            "open": 13.40,
            "dayHigh": 13.55,
            "dayLow": 12.80,
            "lastVolume": 30_000_000,
        },
    )
    from src.dalton import extended_hours
    from src.data_client.yfinance import data_source as yf_ds

    with (
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.dalton.extended_hours.enrich_yfinance_snapshot_extended_hours",
            new=create_autospec(
                extended_hours.enrich_yfinance_snapshot_extended_hours,
                side_effect=lambda snap, sym, tk: snap,
            ),
        ),
    ):
        snap = _fetch_single_snapshot("2525.HK")
    assert snap is not None
    assert snap["price"] == 12.90
    assert snap["previous_close"] is None
    assert snap["change"] is None
    assert snap["change_percent"] is None


def test_fetch_single_snapshot_resumption_day_reports_unknown():
    # The production symptom (2026-10-26): the quote prints on the resumed
    # session at 13.57 while fast_info's previous close still says the frozen
    # 15.47, which the last traded bar (10/12) confirms — the snapshot must
    # not publish that pair as a −12.28% day (the real move was ~+8.6%).
    # 1793002099 = 2026-10-26 16:08:19 HKT, the resumed session's print time.
    ticker = _stub_ticker(
        _frozen_hk_rows(),
        fast_info={
            "lastPrice": 13.57,
            "regularMarketPreviousClose": 15.47,
            "open": 13.40,
            "dayHigh": 13.55,
            "dayLow": 12.80,
            "lastVolume": 48_924_388,
        },
        regular_market_time=1793002099,
    )
    from src.dalton import extended_hours
    from src.data_client.yfinance import data_source as yf_ds

    with (
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.dalton.extended_hours.enrich_yfinance_snapshot_extended_hours",
            new=create_autospec(
                extended_hours.enrich_yfinance_snapshot_extended_hours,
                side_effect=lambda snap, sym, tk: snap,
            ),
        ),
    ):
        snap = _fetch_single_snapshot("2525.HK")
    assert snap is not None
    assert snap["price"] == 13.57
    assert snap["previous_close"] is None
    assert snap["change"] is None
    assert snap["change_percent"] is None


def test_fetch_single_snapshot_normal_day_unchanged():
    # One valid session before the quote, fast_info agrees → same numbers the
    # old code produced.
    from src.dalton import extended_hours
    from src.data_client.yfinance import data_source as yf_ds

    ticker = _stub_ticker(
        [("2026-10-26", 13.57, 48_924_388), ("2026-10-27", 12.90, 30_000_000)],
        fast_info={
            "lastPrice": 12.90,
            "regularMarketPreviousClose": 13.57,
            "open": 13.40,
            "dayHigh": 13.55,
            "dayLow": 12.80,
            "lastVolume": 30_000_000,
        },
    )
    with (
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.dalton.extended_hours.enrich_yfinance_snapshot_extended_hours",
            new=create_autospec(
                extended_hours.enrich_yfinance_snapshot_extended_hours,
                side_effect=lambda snap, sym, tk: snap,
            ),
        ),
    ):
        snap = _fetch_single_snapshot("2525.HK")
    assert snap is not None
    assert snap["previous_close"] == 13.57
    assert snap["change"] == pytest.approx(-0.67)
    assert snap["change_percent"] == pytest.approx((12.90 - 13.57) / 13.57 * 100, abs=1e-4)


def test_fetch_single_snapshot_equity_long_suspension_reports_unknown():
    # EQUITY suspended >1mo: 1mo window is all zero-volume fills at 15.47 and
    # the bar-derived previous close agrees with it — still unknown.
    from src.dalton import extended_hours
    from src.data_client.yfinance import data_source as yf_ds

    ticker = _stub_ticker(
        [("2026-09-21", 15.47, 0.0), ("2026-10-20", 15.47, 0.0),
         ("2026-10-26", 15.47, 0.0), ("2026-10-27", 12.90, 0.0)],
        fast_info={
            "lastPrice": 12.90,
            "regularMarketPreviousClose": 15.47,
            "open": 13.40,
            "dayHigh": 13.55,
            "dayLow": 12.80,
            "lastVolume": 0,
        },
        quote_type="EQUITY",
    )
    with (
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.dalton.extended_hours.enrich_yfinance_snapshot_extended_hours",
            new=create_autospec(
                extended_hours.enrich_yfinance_snapshot_extended_hours,
                side_effect=lambda snap, sym, tk: snap,
            ),
        ),
    ):
        snap = _fetch_single_snapshot("2525.HK")
    assert snap is not None
    assert snap["price"] == 12.90
    assert snap["previous_close"] is None
    assert snap["change"] is None
    assert snap["change_percent"] is None


def test_fetch_single_snapshot_unavailable_history_reports_unknown():
    # Round-2 fix: the 1mo history fetch returns nothing (timeout/empty), so
    # the fast_info previous close cannot be confirmed — the snapshot must
    # not publish it or a change percent built on it.
    from src.dalton import extended_hours
    from src.data_client.yfinance import data_source as yf_ds

    ticker = _stub_ticker(
        None,
        fast_info={
            "lastPrice": 12.90,
            "regularMarketPreviousClose": 15.47,
            "open": 13.40,
            "dayHigh": 13.55,
            "dayLow": 12.80,
            "lastVolume": 30_000_000,
        },
    )
    with (
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.dalton.extended_hours.enrich_yfinance_snapshot_extended_hours",
            new=create_autospec(
                extended_hours.enrich_yfinance_snapshot_extended_hours,
                side_effect=lambda snap, sym, tk: snap,
            ),
        ),
    ):
        snap = _fetch_single_snapshot("2525.HK")
    assert snap is not None
    assert snap["price"] == 12.90
    assert snap["previous_close"] is None
    assert snap["change"] is None
    assert snap["change_percent"] is None


def test_snapshot_from_history_skips_frozen_previous_row():
    # The snapshot builds from 5d bars; a missing/unconfirmed previous close
    # must not be filled in as a 0% day.
    from src.dalton import extended_hours
    from src.data_client.yfinance import data_source as yf_ds

    ticker = create_autospec(yf.Ticker, instance=True)
    rows = [
        ("2026-10-20", 15.47, 0.0),
        ("2026-10-23", 15.47, 0.0),
        ("2026-10-26", 13.57, 48_924_388),
    ]
    ticker.history.return_value = _history_frame(rows)
    ticker.history_metadata = {
        "regularMarketPrice": 13.57,
        "regularMarketTime": 1793002099,
        "exchangeTimezoneName": "Asia/Hong_Kong",
    }
    with (
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.dalton.extended_hours.enrich_yfinance_snapshot_extended_hours",
            new=create_autospec(
                extended_hours.enrich_yfinance_snapshot_extended_hours,
                side_effect=lambda snap, sym, tk: snap,
            ),
        ),
    ):
        snap = _fetch_single_snapshot("2525.HK")
    assert snap is not None
    assert snap["price"] == 13.57
    assert snap["previous_close"] is None
    assert snap["change"] is None
    assert snap["change_percent"] is None
    assert datetime.fromtimestamp(snap["as_of"] / 1000, tz=timezone.utc) is not None


def test_fetch_single_snapshot_resumption_day_only_today_bar_validates_fallback():
    # Resumption day 2525.HK (2026-10-26): 5d history returns only 2026-10-26
    # (Close=13.57, Volume=48_924_388), while 1d fallback chartPreviousClose is
    # 15.47. The fallback previous close must still pass through
    # validated_previous_close and return unknown (None), never 15.47 (-12.28%).
    from src.dalton import extended_hours
    from src.data_client.yfinance import data_source as yf_ds

    ticker = create_autospec(yf.Ticker, instance=True)
    only_today = [("2026-10-26", 13.57, 48_924_388)]
    ticker.history.return_value = _history_frame(only_today)
    ticker.history_metadata = {
        "regularMarketPrice": 13.57,
        "regularMarketTime": 1793002099,
        "exchangeTimezoneName": "Asia/Hong_Kong",
        "chartPreviousClose": 15.47,
    }
    with (
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.dalton.extended_hours.enrich_yfinance_snapshot_extended_hours",
            new=create_autospec(
                extended_hours.enrich_yfinance_snapshot_extended_hours,
                side_effect=lambda snap, sym, tk: snap,
            ),
        ),
    ):
        snap = _fetch_single_snapshot("2525.HK")
    assert snap is not None
    assert snap["price"] == 13.57
    assert snap["previous_close"] is None
    assert snap["change"] is None
    assert snap["change_percent"] is None


def test_fetch_single_snapshot_5d_zero_volume_window_uses_1mo_for_validation():
    # Quote on 2026-10-27 at 12.90: 5d returns only 10/20–10/23 (Close=15.47,
    # Volume=0) and 1d fallback chartPreviousClose is 15.47. A 5d validation
    # window would see any_volume=False and let 15.47 (-16.61%) through; the 1mo
    # validation window sees earlier traded sessions (10/08–10/12) and rejects it.
    from src.dalton import extended_hours
    from src.data_client.yfinance import data_source as yf_ds

    ticker = create_autospec(yf.Ticker, instance=True)
    rows_5d = [
        ("2026-10-20", 15.47, 0.0),
        ("2026-10-21", 15.47, 0.0),
        ("2026-10-22", 15.47, 0.0),
        ("2026-10-23", 15.47, 0.0),
    ]
    rows_1mo = _frozen_hk_rows()[:-1]
    ticker.history.side_effect = (
        lambda *a, **kw: _history_frame(rows_1mo)
        if kw.get("period") == "1mo"
        else _history_frame(rows_5d)
    )
    ticker.history_metadata = {
        "regularMarketPrice": 12.90,
        "regularMarketTime": 1793088499,
        "exchangeTimezoneName": "Asia/Hong_Kong",
        "chartPreviousClose": 15.47,
    }
    with (
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.dalton.extended_hours.enrich_yfinance_snapshot_extended_hours",
            new=create_autospec(
                extended_hours.enrich_yfinance_snapshot_extended_hours,
                side_effect=lambda snap, sym, tk: snap,
            ),
        ),
    ):
        snap = _fetch_single_snapshot("2525.HK")
    assert snap is not None
    assert snap["price"] == 12.90
    assert snap["previous_close"] is None
    assert snap["change"] is None
    assert snap["change_percent"] is None


# ---------------------------------------------------------------------------
# P4a: company overview (_get_realtime_quote) & sector ETF (_get_single_sector_perf)
# ---------------------------------------------------------------------------


def _stale_hk_rows() -> list[tuple[str, float, float]]:
    # Daily bars froze / stopped updating at 2026-10-12 (15.47), while a
    # 2026-10-27 quote carries a newer fast_info previous close (13.57).
    return [
        ("2026-10-08", 15.6, 2_000_000),
        ("2026-10-09", 15.5, 1_800_000),
        ("2026-10-12", 15.47, 2_400_000),
    ]


def test_realtime_quote_reports_unknown_on_2525_hk_frozen_conflict():
    # 2525.HK on 2026-10-27: price 12.90, fast_info still rides the frozen
    # 15.47 while 10/26 closed 13.57 → must return None, never -16.61% or 0.0.
    from src.data_client.yfinance import data_source as yf_ds, financial_source as yf_fin

    ticker = _stub_ticker(
        _frozen_hk_rows()[:-1],
        fast_info={
            "lastPrice": 12.90,
            "regularMarketPreviousClose": 15.47,
            "open": 13.40,
            "dayHigh": 13.55,
            "dayLow": 12.80,
            "lastVolume": 30_000_000,
        },
    )
    with (
        patch(
            "src.data_client.yfinance.financial_source.yahoo_ticker",
            new=create_autospec(yf_fin.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker),
        ),
    ):
        rows = _get_realtime_quote("2525.HK")
    assert len(rows) == 1
    q = rows[0]
    assert q["price"] == 12.90
    assert q["previousClose"] is None
    assert q["change"] is None
    assert q["changePercentage"] is None


def test_realtime_quote_resumption_day_reports_unknown():
    # 2525.HK on 2026-10-26 (resumption day itself): zero-volume fills sit
    # between 10/12 and 10/26, so previousClose and changePercentage are None.
    from src.data_client.yfinance import data_source as yf_ds, financial_source as yf_fin

    ticker = _stub_ticker(
        _frozen_hk_rows(),
        fast_info={
            "lastPrice": 13.57,
            "regularMarketPreviousClose": 15.47,
            "open": 13.40,
            "dayHigh": 13.55,
            "dayLow": 12.80,
            "lastVolume": 48_924_388,
        },
        regular_market_time=1793002099,
    )
    with (
        patch(
            "src.data_client.yfinance.financial_source.yahoo_ticker",
            new=create_autospec(yf_fin.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker),
        ),
    ):
        q = _get_realtime_quote("2525.HK")[0]
    assert q["price"] == 13.57
    assert q["previousClose"] is None
    assert q["change"] is None
    assert q["changePercentage"] is None


@pytest.mark.parametrize("fast_prev", [None, 13.57])
def test_realtime_quote_post_resumption_uses_last_real_trading_day(
    fast_prev: float | None,
):
    # After 10/13–10/23 suspension (0-volume fills) and 10/26 resumption
    # (13.57, traded volume), a 10/27 quote takes 10/26 (13.57) as previousClose.
    from src.data_client.yfinance import data_source as yf_ds, financial_source as yf_fin

    fast_info: dict[str, object] = {
        "lastPrice": 12.90,
        "open": 13.40,
        "dayHigh": 13.55,
        "dayLow": 12.80,
        "lastVolume": 30_000_000,
    }
    if fast_prev is not None:
        fast_info["regularMarketPreviousClose"] = fast_prev
    ticker = _stub_ticker(_frozen_hk_rows(), fast_info=fast_info)
    with (
        patch(
            "src.data_client.yfinance.financial_source.yahoo_ticker",
            new=create_autospec(yf_fin.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker),
        ),
    ):
        q = _get_realtime_quote("2525.HK")[0]
    assert q["price"] == 12.90
    assert q["previousClose"] == 13.57
    assert q["change"] == pytest.approx(-0.67)
    assert q["changePercentage"] == pytest.approx((12.90 - 13.57) / 13.57 * 100, abs=1e-4)


def test_realtime_quote_stale_daily_bars_reports_unknown():
    # Stale daily history ending 2026-10-12 (15.47) disagrees with fast_info's
    # 13.57 on 2026-10-27 → previousClose and change come back None.
    from src.data_client.yfinance import data_source as yf_ds, financial_source as yf_fin

    ticker = _stub_ticker(
        _stale_hk_rows(),
        fast_info={
            "lastPrice": 12.90,
            "regularMarketPreviousClose": 13.57,
        },
    )
    with (
        patch(
            "src.data_client.yfinance.financial_source.yahoo_ticker",
            new=create_autospec(yf_fin.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker),
        ),
    ):
        q = _get_realtime_quote("2525.HK")[0]
    assert q["price"] == 12.90
    assert q["previousClose"] is None
    assert q["change"] is None
    assert q["changePercentage"] is None


@pytest.mark.parametrize("fast_prev", [15.47, None])
def test_realtime_quote_empty_history_reports_unknown_not_zero(
    fast_prev: float | None,
):
    # Empty/unavailable daily history: previousClose, change, changePercentage
    # must be None, never coerced to 0.0.
    from src.data_client.yfinance import data_source as yf_ds, financial_source as yf_fin

    fast_info: dict[str, object] = {"lastPrice": 12.90}
    if fast_prev is not None:
        fast_info["regularMarketPreviousClose"] = fast_prev
    ticker = _stub_ticker(None, fast_info=fast_info)
    with (
        patch(
            "src.data_client.yfinance.financial_source.yahoo_ticker",
            new=create_autospec(yf_fin.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker),
        ),
    ):
        q = _get_realtime_quote("2525.HK")[0]
    assert q["price"] == 12.90
    assert q["previousClose"] is None
    assert q["change"] is None
    assert q["changePercentage"] is None


def test_realtime_quote_normal_symbol_unchanged():
    from src.data_client.yfinance import data_source as yf_ds, financial_source as yf_fin

    ticker = _stub_ticker(
        [("2026-10-26", 13.57, 48_924_388), ("2026-10-27", 12.90, 30_000_000)],
        fast_info={
            "lastPrice": 12.90,
            "regularMarketPreviousClose": 13.57,
            "open": 13.40,
            "dayHigh": 13.55,
            "dayLow": 12.80,
            "lastVolume": 30_000_000,
        },
    )
    with (
        patch(
            "src.data_client.yfinance.financial_source.yahoo_ticker",
            new=create_autospec(yf_fin.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker),
        ),
    ):
        q = _get_realtime_quote("2525.HK")[0]
    assert q["price"] == 12.90
    assert q["previousClose"] == 13.57
    assert q["change"] == pytest.approx(-0.67)
    assert q["changePercentage"] == pytest.approx((12.90 - 13.57) / 13.57 * 100, abs=1e-4)


@pytest.mark.asyncio
async def test_company_overview_formats_unknown_prev_close_without_zero_or_error():
    # Upper-layer company overview formatting: when previousClose/change are
    # None, _provider_price_line omits the move (never "+0.00%" or "-16.61%"),
    # the Previous Close row is omitted, and the artifact quote carries None.
    from src.data_client.financial_data_provider import FinancialDataProvider
    from src.data_client.market_data_provider import MarketDataProvider
    from src.data_client.yfinance import data_source as yf_ds, financial_source as yf_fin
    from src.tools.market_data import company as company_mod

    ticker = _stub_ticker(
        _frozen_hk_rows()[:-1],
        fast_info={
            "lastPrice": 12.90,
            "regularMarketPreviousClose": 15.47,
            "open": 13.40,
            "dayHigh": 13.55,
            "dayLow": 12.80,
            "lastVolume": 30_000_000,
            "currency": "HKD",
            "exchange": "HKG",
            "marketCap": 5_000_000_000,
        },
        info={
            "longName": "HesHeng Corp",
            "sector": "Industrials",
            "industry": "Machinery",
        },
    )
    fin_provider = FinancialDataProvider(financial=YFinanceFinancialSource())
    mkt_provider = create_autospec(MarketDataProvider, instance=True)
    mkt_provider.get_snapshots.return_value = []

    with (
        patch(
            "src.data_client.yfinance.financial_source.yahoo_ticker",
            new=create_autospec(yf_fin.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.tools.market_data.company.get_financial_data_provider",
            new=create_autospec(
                company_mod.get_financial_data_provider, return_value=fin_provider
            ),
        ),
        patch(
            "src.tools.market_data.company.get_market_data_provider",
            new=create_autospec(
                company_mod.get_market_data_provider, return_value=mkt_provider
            ),
        ),
        patch(
            "src.tools.market_data.company.display_names",
            new=create_autospec(company_mod.display_names, return_value=(None, None)),
        ),
        patch(
            "src.tools.market_data.company._fmp_request",
            new=create_autospec(company_mod._fmp_request, return_value=[]),
        ),
    ):
        content, artifact = await company_mod.fetch_company_overview("2525.HK")
        rest_artifact = await company_mod.fetch_company_overview_data("2525.HK")

    assert "**Price:** HK$12.90" in content
    assert "-16.61%" not in content
    assert "0.00%" not in content
    assert "| Previous Close |" not in content
    for art in (artifact, rest_artifact):
        assert art["quote"]["price"] == 12.90
        assert art["quote"]["previousClose"] is None
        assert art["quote"]["change"] is None
        assert art["quote"]["changePct"] is None


@pytest.mark.asyncio
async def test_sector_performance_omits_unverified_etf_and_keeps_valid_sectors():
    # Upstream SPDR daily-bar path in fetch_sector_performance:
    # a fund missing the newest session's daily bar is omitted from the table
    # and artifact, while funds with that session's bar render normally.
    from src.data_client.market_data_provider import MarketDataProvider, ProviderEntry
    from src.data_client.yfinance import data_source as yf_ds
    from src.data_client.yfinance.data_source import YFinanceDataSource
    from src.tools.market_data import market_overview as mo_mod

    valid_ticker = _stub_ticker(
        [("2026-10-26", 200.0, 10_000_000), ("2026-10-27", 203.0, 12_000_000)],
        fast_info={"lastPrice": 203.0, "regularMarketPreviousClose": 200.0},
    )
    stale_session_ticker = _stub_ticker(
        [("2026-10-22", 100.0, 10_000_000), ("2026-10-23", 101.0, 10_000_000)],
        fast_info={"lastPrice": 101.0, "regularMarketPreviousClose": 100.0},
    )

    def _pick_ticker(sym: str) -> object:
        return valid_ticker if sym == "XLV" else stale_session_ticker

    mkt_provider = MarketDataProvider(
        [ProviderEntry("yfinance", YFinanceDataSource(), {"all"})]
    )
    with (
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, side_effect=_pick_ticker),
        ),
        patch(
            "src.tools.market_data.market_overview.get_market_data_provider",
            new=create_autospec(
                mo_mod.get_market_data_provider, return_value=mkt_provider
            ),
        ),
    ):
        content, artifact = await mo_mod.fetch_sector_performance(date="2026-10-27")

    assert "| Health Care | XLV | +1.50% |" in content
    assert "| Information Technology | XLK |" not in content
    assert "_No bar for 2026-10-27:" in content and "Information Technology (XLK)" in content
    assert artifact == {
        "type": "sector_performance",
        "date": "2026-10-27",
        "in_progress": False,
        "sectors": [{"sector": "Health Care", "changePercentage": 1.5}],
    }


@pytest.mark.asyncio
async def test_sector_etf_extended_hours_uses_regular_session_change():
    # Previous close 100, regular close 105 (+5.00%), after-hours 106.
    # Sector performance must report the regular session's +5.00% from daily
    # closes, not the extended-hours change_percent.
    from src.dalton import extended_hours
    from src.data_client.market_data_provider import MarketDataProvider, ProviderEntry
    from src.data_client.yfinance import data_source as yf_ds
    from src.data_client.yfinance.data_source import YFinanceDataSource
    from src.tools.market_data import market_overview as mo_mod

    et = ZoneInfo("America/New_York")
    reg_close_dt = datetime(2026, 10, 27, 16, 0, tzinfo=et)
    post_dt = datetime(2026, 10, 27, 17, 0, tzinfo=et)
    now_dt = datetime(2026, 10, 27, 17, 5, tzinfo=et)

    ticker = create_autospec(yf.Ticker, instance=True)
    ticker.history.return_value = _history_frame(
        [("2026-10-26", 100.0, 10_000_000), ("2026-10-27", 105.0, 12_000_000)]
    )
    ticker.history_metadata = {
        "exchangeTimezoneName": "America/New_York",
        "regularMarketPrice": 105.0,
        "regularMarketTime": int(reg_close_dt.timestamp()),
    }
    ticker.info = {
        "marketState": "POST",
        "postMarketPrice": 106.0,
        "postMarketTime": int(post_dt.timestamp()),
    }
    empty_ticker = _stub_ticker(None, fast_info={"lastPrice": 100.0})

    def _pick_ticker(sym: str) -> object:
        return ticker if sym == "XLK" else empty_ticker

    mkt_provider = MarketDataProvider(
        [ProviderEntry("yfinance", YFinanceDataSource(), {"all"})]
    )
    with (
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, side_effect=_pick_ticker),
        ),
        patch(
            "src.dalton.extended_hours._now_utc",
            new=create_autospec(
                extended_hours._now_utc,
                return_value=now_dt.astimezone(timezone.utc),
            ),
        ),
        patch(
            "src.tools.market_data.market_overview.get_market_data_provider",
            new=create_autospec(
                mo_mod.get_market_data_provider, return_value=mkt_provider
            ),
        ),
    ):
        snap = _fetch_single_snapshot("XLK")
        content, artifact = await mo_mod.fetch_sector_performance(date="2026-10-27")

    assert snap is not None
    assert snap["late_trading_change_percent"] == pytest.approx((106.0 - 105.0) / 105.0 * 100.0, abs=1e-4)
    assert snap["regular_trading_change_percent"] == pytest.approx(5.0, abs=1e-4)
    assert snap["change_percent"] != pytest.approx(5.0, abs=1e-4)
    assert "| Information Technology | XLK | +5.00% |" in content
    assert artifact["sectors"] == [
        {"sector": "Information Technology", "changePercentage": 5.0}
    ]


@pytest.mark.asyncio
async def test_realtime_quote_restores_52_week_range_and_avg_volume():
    from src.data_client.financial_data_provider import FinancialDataProvider
    from src.data_client.market_data_provider import MarketDataProvider
    from src.data_client.yfinance import data_source as yf_ds, financial_source as yf_fin
    from src.tools.market_data import company as company_mod

    ticker = _stub_ticker(
        [("2026-10-26", 100.0, 10_000_000), ("2026-10-27", 105.0, 12_000_000)],
        fast_info={
            "lastPrice": 105.0,
            "regularMarketPreviousClose": 100.0,
            "currency": "USD",
            "exchange": "NMS",
            "marketCap": 3_500_000_000_000,
        },
        regular_market_time=int(
            datetime(2026, 10, 27, 16, 0, tzinfo=ZoneInfo("America/New_York")).timestamp()
        ),
        info={
            "longName": "Apple Inc.",
            "sector": "Technology",
            "industry": "Consumer Electronics",
            "fiftyTwoWeekHigh": 260.5,
            "fiftyTwoWeekLow": 165.25,
            "averageVolume": 60_000_000,
            "marketCap": 3_500_000_000_000,
        },
    )
    ticker.history_metadata["exchangeTimezoneName"] = "America/New_York"
    fin_provider = FinancialDataProvider(financial=YFinanceFinancialSource())
    mkt_provider = create_autospec(MarketDataProvider, instance=True)
    mkt_provider.get_snapshots.return_value = []

    with (
        patch(
            "src.data_client.yfinance.financial_source.yahoo_ticker",
            new=create_autospec(yf_fin.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.tools.market_data.company.get_financial_data_provider",
            new=create_autospec(
                company_mod.get_financial_data_provider, return_value=fin_provider
            ),
        ),
        patch(
            "src.tools.market_data.company.get_market_data_provider",
            new=create_autospec(
                company_mod.get_market_data_provider, return_value=mkt_provider
            ),
        ),
        patch(
            "src.tools.market_data.company.display_names",
            new=create_autospec(company_mod.display_names, return_value=(None, None)),
        ),
        patch(
            "src.tools.market_data.company._fmp_request",
            new=create_autospec(company_mod._fmp_request, return_value=[]),
        ),
    ):
        q = _get_realtime_quote("AAPL")[0]
        content, artifact = await company_mod.fetch_company_overview("AAPL")

    assert q["yearHigh"] == 260.5
    assert q["yearLow"] == 165.25
    assert q["avgVolume"] == 60_000_000
    assert "| 52-Week Range | $165.25 - $260.50 |" in content
    assert "(Avg: 60.00M)" in content
    assert artifact["quote"]["yearHigh"] == 260.5
    assert artifact["quote"]["yearLow"] == 165.25
    assert artifact["quote"]["avgVolume"] == 60_000_000




def test_fetch_single_snapshot_quote_type_survives_fallback_history_call():
    # The 5d window lacks the prior session, so the snapshot falls back to
    # history("1d"), which in yfinance replaces history_metadata (empty on a
    # swallowed error). The EQUITY type must be captured before that call, or
    # the all-fill window is read as a volumeless instrument and its fill
    # price (15.47) comes back as a fake previous close.
    from src.dalton import extended_hours
    from src.data_client.yfinance import data_source as yf_ds

    rows = [("2026-09-21", 15.47, 0.0), ("2026-10-20", 15.47, 0.0),
            ("2026-10-26", 15.47, 0.0), ("2026-10-27", 12.90, 0.0)]
    ticker = _stub_ticker(
        rows,
        fast_info={
            "lastPrice": 12.90,
            "regularMarketPreviousClose": 15.47,
            "open": 13.40,
            "dayHigh": 13.55,
            "dayLow": 12.80,
            "lastVolume": 0,
        },
    )
    # Real yfinance carries the type only in history_metadata here.
    ticker.history_metadata["instrumentType"] = "EQUITY"

    def _history(*_args: object, **kwargs: object) -> pd.DataFrame:
        period = kwargs.get("period")
        if period == "5d":
            return _history_frame(rows[-1:])
        if period == "1d":
            # yfinance's history_metadata is a live view: the same object
            # the snapshot already holds goes empty.
            ticker.history_metadata.clear()
            return pd.DataFrame()
        return _history_frame(rows)

    ticker.history.side_effect = _history
    with (
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker),
        ),
        patch(
            "src.dalton.extended_hours.enrich_yfinance_snapshot_extended_hours",
            new=create_autospec(
                extended_hours.enrich_yfinance_snapshot_extended_hours,
                side_effect=lambda snap, sym, tk: snap,
            ),
        ),
    ):
        snap = _fetch_single_snapshot("2525.HK")
    assert snap is not None
    assert snap["previous_close"] is None
    assert snap["change"] is None


def test_fetch_single_snapshot_stamps_previous_close_date_for_hk_and_cn_only():
    """Lane 270: HK and CN yfinance snapshots stamp previous_close_date from
    the confirming daily bar (e.g. 2026-12-03 when Yahoo missed 2026-12-04),
    while US and other foreign markets (e.g. JP) remain unchanged.
    """
    from src.dalton import extended_hours
    from src.data_client.yfinance import data_source as yf_ds

    mon_open_sh = int(datetime(2026, 12, 7, 9, 31, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
    ticker_cn = _stub_ticker(
        [("2026-12-03", 211.65, 10_000_000), ("2026-12-07", 203.00, 1_000_000)],
        fast_info={"lastPrice": 203.00, "regularMarketPreviousClose": 211.65},
        regular_market_time=mon_open_sh,
        quote_type="EQUITY",
    )
    ticker_cn.history_metadata["exchangeTimezoneName"] = "Asia/Shanghai"

    with (
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker_cn),
        ),
        patch(
            "src.dalton.extended_hours.enrich_yfinance_snapshot_extended_hours",
            new=create_autospec(
                extended_hours.enrich_yfinance_snapshot_extended_hours,
                side_effect=lambda snap, sym, tk: snap,
            ),
        ),
    ):
        snap_cn = _fetch_single_snapshot("300750.SZ")
    assert snap_cn is not None
    assert snap_cn["previous_close"] == 211.65
    assert snap_cn["previous_close_date"] == "2026-12-03"
    assert snap_cn["previous_close_confirmed"] == 211.65

    mon_open_hk = int(datetime(2026, 12, 7, 9, 35, tzinfo=ZoneInfo("Asia/Hong_Kong")).timestamp())
    ticker_hk = _stub_ticker(
        [("2026-12-04", 22.30, 5_000_000), ("2026-12-07", 21.20, 1_000_000)],
        fast_info={"lastPrice": 21.20, "regularMarketPreviousClose": 22.30},
        regular_market_time=mon_open_hk,
        quote_type="EQUITY",
    )
    ticker_hk.history_metadata["exchangeTimezoneName"] = "Asia/Hong_Kong"

    with (
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker_hk),
        ),
        patch(
            "src.dalton.extended_hours.enrich_yfinance_snapshot_extended_hours",
            new=create_autospec(
                extended_hours.enrich_yfinance_snapshot_extended_hours,
                side_effect=lambda snap, sym, tk: snap,
            ),
        ),
    ):
        snap_hk = _fetch_single_snapshot("2338.HK")
    assert snap_hk is not None
    assert snap_hk["previous_close"] == 22.30
    assert snap_hk["previous_close_date"] == "2026-12-04"
    assert snap_hk["previous_close_confirmed"] == 22.30

    mon_open_us = int(datetime(2026, 12, 7, 10, 0, tzinfo=ZoneInfo("America/New_York")).timestamp())
    ticker_us = _stub_ticker(
        [("2026-12-04", 100.0, 20_000_000), ("2026-12-07", 95.5, 5_000_000)],
        fast_info={"lastPrice": 95.5, "regularMarketPreviousClose": 100.0},
        regular_market_time=mon_open_us,
        quote_type="EQUITY",
    )
    ticker_us.history_metadata["exchangeTimezoneName"] = "America/New_York"

    with (
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker_us),
        ),
        patch(
            "src.dalton.extended_hours.enrich_yfinance_snapshot_extended_hours",
            new=create_autospec(
                extended_hours.enrich_yfinance_snapshot_extended_hours,
                side_effect=lambda snap, sym, tk: snap,
            ),
        ),
    ):
        snap_us = _fetch_single_snapshot("NVDA")
    assert snap_us is not None
    assert snap_us["previous_close"] == 100.0
    assert "previous_close_date" not in snap_us

    mon_open_jp = int(datetime(2026, 12, 7, 10, 0, tzinfo=ZoneInfo("Asia/Tokyo")).timestamp())
    ticker_jp = _stub_ticker(
        [("2026-12-04", 2500.0, 8_000_000), ("2026-12-07", 2350.0, 2_000_000)],
        fast_info={"lastPrice": 2350.0, "regularMarketPreviousClose": 2500.0},
        regular_market_time=mon_open_jp,
        quote_type="EQUITY",
    )
    ticker_jp.history_metadata["exchangeTimezoneName"] = "Asia/Tokyo"

    with (
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker_jp),
        ),
        patch(
            "src.dalton.extended_hours.enrich_yfinance_snapshot_extended_hours",
            new=create_autospec(
                extended_hours.enrich_yfinance_snapshot_extended_hours,
                side_effect=lambda snap, sym, tk: snap,
            ),
        ),
    ):
        snap_jp = _fetch_single_snapshot("7203.T")
    assert snap_jp is not None
    assert snap_jp["previous_close"] == 2500.0
    assert "previous_close_date" not in snap_jp
    assert "previous_close_confirmed" not in snap_jp


def test_fetch_single_snapshot_zero_volume_fill_omits_previous_close_date():
    """第 3 轮回归（Yahoo 零成交填充行不写 previous_close_date / previous_close_confirmed）：
    当用于校验的日线行成交量为 0（例如缺失 quote_type 时的零成交填充行）时，
    港/A 股快照不写 previous_close_date 和 previous_close_confirmed。
    """
    from src.dalton import extended_hours
    from src.data_client.yfinance import data_source as yf_ds

    mon_open_hk = int(datetime(2026, 12, 7, 9, 35, tzinfo=ZoneInfo("Asia/Hong_Kong")).timestamp())
    ticker_zero_vol = _stub_ticker(
        [("2026-12-04", 22.30, 0.0), ("2026-12-07", 21.20, 0.0)],
        fast_info={"lastPrice": 21.20, "regularMarketPreviousClose": 22.30},
        regular_market_time=mon_open_hk,
        quote_type=None,
    )
    ticker_zero_vol.history_metadata["exchangeTimezoneName"] = "Asia/Hong_Kong"

    with (
        patch(
            "src.data_client.yfinance.data_source.yahoo_ticker",
            new=create_autospec(yf_ds.yahoo_ticker, return_value=ticker_zero_vol),
        ),
        patch(
            "src.dalton.extended_hours.enrich_yfinance_snapshot_extended_hours",
            new=create_autospec(
                extended_hours.enrich_yfinance_snapshot_extended_hours,
                side_effect=lambda snap, sym, tk: snap,
            ),
        ),
    ):
        snap = _fetch_single_snapshot("2338.HK")
    assert snap is not None
    assert snap["previous_close"] == 22.30
    assert "previous_close_date" not in snap
    assert "previous_close_confirmed" not in snap

    from src.data_client.yfinance.yahoo import validated_previous_close_with_date

    # When chart/fast_info prev_close differs slightly within tolerance (100.09 vs daily bar 100.00),
    # confirmed_daily_close carries the traded daily bar's close (100.00), not fast_info's 100.09.
    assert validated_previous_close_with_date(
        100.09, [("2026-12-04", 100.00, 1_000_000)], "2026-12-07", quote_type="EQUITY"
    ) == (100.09, "2026-12-04", 100.00)
