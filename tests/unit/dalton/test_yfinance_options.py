"""Tests for yfinance options fallback (MarketIntelSource, registry, quotes, MCP).

Every test double uses ``create_autospec`` — no bare ``AsyncMock`` / ``Mock``
and no live network access.
"""

from __future__ import annotations

import json
from collections import namedtuple
from unittest.mock import create_autospec, patch

import pandas as pd
import pytest
import yfinance as yf
from yfinance.exceptions import YFPricesMissingError, YFRateLimitError

from src.data_client import options_fallback as opt_fb
from src.data_client import yfinance_options as yf_opts
from src.data_client.base import MarketIntelSource
from src.data_client.financial_data_provider import (
    FinancialDataProvider,
    RoutedMarketIntelSource,
)
from src.data_client.langalpha_data.client import LangAlphaDataClient
from src.data_client.langalpha_data.market_intel_source import (
    LangAlphaDataMarketIntelSource,
)
from src.data_client.registry import get_financial_data_provider
from src.data_client.yfinance_options import (
    OPTIONS_DELAY_NOTE,
    YFinanceOptionsMarketIntelSource,
    parse_occ_ticker,
    to_occ_ticker,
    to_yfinance_contract_symbol,
)
from src.tools.market_data.quotes import fetch_market_movers, fetch_options_chain

_OptionsTuple = namedtuple("Options", ["calls", "puts", "underlying"])


def _make_ticker_double(
    *,
    expirations: tuple[str, ...] = (),
    chains: dict[str, _OptionsTuple | Exception] | None = None,
    history_df: pd.DataFrame | None = None,
    history_error: Exception | None = None,
):
    """Build a ``create_autospec(yf.Ticker, instance=True)`` double."""
    ticker = create_autospec(yf.Ticker, instance=True)
    ticker.options = expirations
    chain_map = chains or {}

    def _option_chain(date=None, tz=None):
        del tz
        if date not in chain_map:
            raise ValueError(f"Expiration `{date}` cannot be found.")
        value = chain_map[date]
        if isinstance(value, Exception):
            raise value
        return value

    ticker.option_chain.side_effect = _option_chain
    if history_error is not None:
        ticker.history.side_effect = history_error
    else:
        ticker.history.return_value = (
            history_df if history_df is not None else pd.DataFrame()
        )
    return ticker


def _sample_calls_df() -> pd.DataFrame:
    return pd.DataFrame([
        {
            "contractSymbol": "NVDA261211C00135000",
            "lastTradeDate": pd.Timestamp("2026-12-10 19:30:00", tz="UTC"),
            "strike": 135.0,
            "lastPrice": 8.40,
            "bid": 8.20,
            "ask": 8.60,
            "change": 0.45,
            "percentChange": 5.66,
            "volume": 1250.0,
            "openInterest": 4300.0,
            "impliedVolatility": 0.482,
            "inTheMoney": True,
            "contractSize": "REGULAR",
            "currency": "USD",
        },
        {
            "contractSymbol": "NVDA261211C00145000",
            "lastTradeDate": pd.NaT,
            "strike": 145.0,
            "lastPrice": 2.15,
            "bid": float("nan"),
            "ask": 2.30,
            "change": float("nan"),
            "percentChange": float("nan"),
            "volume": float("nan"),
            "openInterest": float("nan"),
            "impliedVolatility": float("nan"),
            "inTheMoney": False,
            "contractSize": "REGULAR",
            "currency": "USD",
        },
    ])


def _sample_puts_df() -> pd.DataFrame:
    return pd.DataFrame([
        {
            "contractSymbol": "NVDA261211P00140000",
            "lastTradeDate": pd.Timestamp("2026-12-10 20:15:00", tz="UTC"),
            "strike": 140.0,
            "lastPrice": 4.10,
            "bid": 4.00,
            "ask": 4.20,
            "change": -0.30,
            "percentChange": -6.82,
            "volume": 980.0,
            "openInterest": 6120.0,
            "impliedVolatility": 0.515,
            "inTheMoney": False,
            "contractSize": "REGULAR",
            "currency": "USD",
        },
    ])


def _sample_chain() -> _OptionsTuple:
    return _OptionsTuple(
        calls=_sample_calls_df(),
        puts=_sample_puts_df(),
        underlying={"regularMarketPrice": 141.5, "marketState": "REGULAR"},
    )


# ---------------------------------------------------------------------------
# OCC contract symbol conversion & index symbol preservation
# ---------------------------------------------------------------------------


class TestOccAndIndexSymbols:
    def test_to_occ_ticker(self):
        assert to_occ_ticker("NVDA261211P00140000") == "O:NVDA261211P00140000"
        assert to_occ_ticker("O:NVDA261211P00140000") == "O:NVDA261211P00140000"
        assert to_occ_ticker("  nvda261211p00140000 ") == "O:NVDA261211P00140000"
        assert to_occ_ticker("") == ""

    def test_to_yfinance_contract_symbol(self):
        assert to_yfinance_contract_symbol("O:NVDA261211P00140000") == "NVDA261211P00140000"
        assert to_yfinance_contract_symbol("NVDA261211P00140000") == "NVDA261211P00140000"
        assert to_yfinance_contract_symbol(" o:nvda261211p00140000 ") == "NVDA261211P00140000"

    def test_parse_occ_ticker_valid_and_invalid(self):
        assert parse_occ_ticker("O:NVDA261211P00140000") == (
            "NVDA",
            "2026-12-11",
            "put",
            140.0,
        )
        assert parse_occ_ticker("NVDA261211C00142500") == (
            "NVDA",
            "2026-12-11",
            "call",
            142.5,
        )
        assert parse_occ_ticker("JUNK") is None
        assert parse_occ_ticker("O:NVDA269999P00140000") is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("symbol", ["^GSPC", "GSPC"])
    async def test_index_underlying_preserves_caret_via_yahoo_symbol(self, symbol):
        ticker = _make_ticker_double(expirations=())
        factory = create_autospec(yf_opts._make_ticker, return_value=ticker)
        source = YFinanceOptionsMarketIntelSource()

        with patch.object(yf_opts, "_make_ticker", new=factory):
            await source.get_options_chain(symbol)

        factory.assert_called_once_with("^GSPC")


# ---------------------------------------------------------------------------
# YFinanceOptionsMarketIntelSource: chain, filtering, field mapping, errors
# ---------------------------------------------------------------------------


class TestYFinanceOptionsChain:
    @pytest.mark.asyncio
    async def test_field_mapping_nan_cleaning_and_vendor_free_source_note(self):
        ticker = _make_ticker_double(
            expirations=("2026-12-11",),
            chains={"2026-12-11": _sample_chain()},
        )
        factory = create_autospec(yf_opts._make_ticker, return_value=ticker)
        source = YFinanceOptionsMarketIntelSource()

        with patch.object(yf_opts, "_make_ticker", new=factory):
            result = await source.get_options_chain("NVDA", limit=10)

        assert result["source"] == "yfinance"
        assert result["source_note"] == OPTIONS_DELAY_NOTE
        assert "note" not in result
        assert "yfinance" not in result["source_note"].lower()
        assert "yahoo" not in result["source_note"].lower()
        assert result["truncated"] is False
        assert len(result["results"]) == 3

        call_full, call_nan, put_row = result["results"]
        assert call_full == {
            "ticker": "O:NVDA261211C00135000",
            "underlying_ticker": "NVDA",
            "contract_type": "call",
            "expiration_date": "2026-12-11",
            "strike_price": 135.0,
            "shares_per_contract": 100,
            "exercise_style": None,
            "primary_exchange": None,
            "bid": 8.20,
            "ask": 8.60,
            "last_price": 8.40,
            "volume": 1250,
            "open_interest": 4300,
            "implied_volatility": 0.482,
        }
        assert call_nan["bid"] is None
        assert call_nan["ask"] == 2.30
        assert call_nan["volume"] is None
        assert call_nan["open_interest"] is None
        assert call_nan["implied_volatility"] is None
        assert put_row["ticker"] == "O:NVDA261211P00140000"
        assert put_row["contract_type"] == "put"

    @pytest.mark.asyncio
    async def test_filters_by_type_expiry_strike_and_limit(self):
        later_puts = pd.DataFrame([
            {
                "contractSymbol": "NVDA261218P00140000",
                "lastTradeDate": pd.Timestamp("2026-12-10 20:00:00", tz="UTC"),
                "strike": 140.0,
                "lastPrice": 5.0,
                "bid": 4.9,
                "ask": 5.1,
                "change": 0.0,
                "percentChange": 0.0,
                "volume": 100,
                "openInterest": 500,
                "impliedVolatility": 0.50,
                "contractSize": "REGULAR",
            }
        ])
        ticker = _make_ticker_double(
            expirations=("2026-12-11", "2026-12-18", "2027-01-15"),
            chains={
                "2026-12-11": _sample_chain(),
                "2026-12-18": _OptionsTuple(calls=pd.DataFrame(), puts=later_puts, underlying={}),
                "2027-01-15": _sample_chain(),
            },
        )
        factory = create_autospec(yf_opts._make_ticker, return_value=ticker)
        source = YFinanceOptionsMarketIntelSource()

        with patch.object(yf_opts, "_make_ticker", new=factory):
            filtered = await source.get_options_chain(
                "NVDA",
                contract_type="put",
                expiration_date_gte="2026-12-11",
                expiration_date_lte="2026-12-18",
                strike_price_gte=138.0,
                strike_price_lte=142.0,
                limit=10,
            )

        assert [r["ticker"] for r in filtered["results"]] == [
            "O:NVDA261211P00140000",
            "O:NVDA261218P00140000",
        ]
        assert [c.args[0] for c in ticker.option_chain.call_args_list] == [
            "2026-12-11",
            "2026-12-18",
        ]

        ticker.option_chain.reset_mock()
        with patch.object(yf_opts, "_make_ticker", new=factory):
            capped = await source.get_options_chain("NVDA", contract_type="call", limit=1)
        assert len(capped["results"]) == 1
        assert capped["truncated"] is True
        assert ticker.option_chain.call_count == 1

    @pytest.mark.asyncio
    async def test_empty_results_when_no_expirations_or_missing_expiry(self):
        ticker = _make_ticker_double(expirations=("2026-12-11",), chains={})
        factory = create_autospec(yf_opts._make_ticker, return_value=ticker)
        source = YFinanceOptionsMarketIntelSource()

        with patch.object(yf_opts, "_make_ticker", new=factory):
            empty = await source.get_options_chain("FAKE")
        assert empty["results"] == []
        assert empty["truncated"] is False
        assert empty["source_note"] == OPTIONS_DELAY_NOTE

    @pytest.mark.asyncio
    async def test_json_decode_and_upstream_errors_propagate(self):
        ticker = _make_ticker_double(
            expirations=("2026-12-11",),
            chains={"2026-12-11": json.JSONDecodeError("bad json", "", 0)},
        )
        factory = create_autospec(yf_opts._make_ticker, return_value=ticker)
        source = YFinanceOptionsMarketIntelSource()

        with patch.object(yf_opts, "_make_ticker", new=factory):
            with pytest.raises(json.JSONDecodeError):
                await source.get_options_chain("NVDA")


# ---------------------------------------------------------------------------
# YFinanceOptionsMarketIntelSource: snapshot, ohlcv, non-options methods
# ---------------------------------------------------------------------------


class TestYFinanceOptionsOtherMethods:
    @pytest.mark.asyncio
    async def test_snapshot_groups_by_expiry_and_computes_mid(self):
        ticker = _make_ticker_double(
            expirations=("2026-12-11",),
            chains={"2026-12-11": _sample_chain()},
        )
        factory = create_autospec(yf_opts._make_ticker, return_value=ticker)
        source = YFinanceOptionsMarketIntelSource()

        with patch.object(yf_opts, "_make_ticker", new=factory):
            snaps = await source.get_options_snapshot([
                "O:NVDA261211P00140000",
                "O:NVDA261211C00135000",
                "NOT_AN_OPTION",
            ])

        ticker.option_chain.assert_called_once_with("2026-12-11")
        assert [s["ticker"] for s in snaps] == [
            "O:NVDA261211P00140000",
            "O:NVDA261211C00135000",
        ]
        put_snap = snaps[0]
        assert put_snap["market_status"] == "open"
        assert put_snap["session"]["close"] == 4.10
        assert put_snap["session"]["timeframe"] == "DELAYED"
        assert isinstance(put_snap["session"]["last_updated"], int)
        assert put_snap["last_quote"] == {
            "bid": 4.00,
            "ask": 4.20,
            "midpoint": 4.10,
            "timeframe": "DELAYED",
        }
        assert put_snap["implied_volatility"] == 0.515
        assert put_snap["open_interest"] == 6120
        assert put_snap["underlying_asset"] == {
            "ticker": "NVDA",
            "price": 141.5,
            "timeframe": "DELAYED",
        }
        assert put_snap["source_note"] == OPTIONS_DELAY_NOTE

    @pytest.mark.asyncio
    async def test_snapshot_propagates_upstream_error(self):
        ticker = _make_ticker_double(
            expirations=("2026-12-11",),
            chains={"2026-12-11": RuntimeError("upstream down")},
        )
        factory = create_autospec(yf_opts._make_ticker, return_value=ticker)
        source = YFinanceOptionsMarketIntelSource()

        with patch.object(yf_opts, "_make_ticker", new=factory):
            with pytest.raises(RuntimeError, match="upstream down"):
                await source.get_options_snapshot(["O:NVDA261211P00140000"])

    @pytest.mark.asyncio
    async def test_ohlcv_returns_bars_or_empty_on_missing_and_raises_on_error(self):
        idx = pd.DatetimeIndex([
            pd.Timestamp("2026-12-09 00:00:00", tz="America/New_York"),
            pd.Timestamp("2026-12-10 00:00:00", tz="America/New_York"),
        ])
        hist = pd.DataFrame(
            {
                "Open": [3.8, 4.0],
                "High": [4.2, 4.3],
                "Low": [3.7, 3.9],
                "Close": [4.0, 4.1],
                "Volume": [500, 980],
            },
            index=idx,
        )
        ticker = _make_ticker_double(history_df=hist)
        factory = create_autospec(yf_opts._make_ticker, return_value=ticker)
        source = YFinanceOptionsMarketIntelSource()

        with patch.object(yf_opts, "_make_ticker", new=factory):
            bars = await source.get_options_ohlcv(
                "O:NVDA261211P00140000",
                from_date="2026-12-09",
                to_date="2026-12-10",
                interval="1day",
            )
        factory.assert_called_once_with("NVDA261211P00140000")
        assert ticker.history.call_args.kwargs["raise_errors"] is True
        assert len(bars) == 2
        assert bars[0]["date"] == "2026-12-09"
        assert bars[1]["close"] == 4.1

        # Explicit missing-prices error (no status_code) -> empty list (no data).
        missing_ticker = _make_ticker_double(
            history_error=YFPricesMissingError("NVDA261211P00140000", "(1d 2026-12-08 -> 2026-12-11)")
        )
        missing_factory = create_autospec(yf_opts._make_ticker, return_value=missing_ticker)
        with patch.object(yf_opts, "_make_ticker", new=missing_factory):
            assert await source.get_options_ohlcv("O:NVDA261211P00140000", interval="1day") == []

        # YFPricesMissingError carrying a Yahoo HTTP status_code propagates as failure.
        http_err_ticker = _make_ticker_double(
            history_error=YFPricesMissingError("NVDA261211P00140000", "(Yahoo status_code = 500)")
        )
        http_err_factory = create_autospec(yf_opts._make_ticker, return_value=http_err_ticker)
        with patch.object(yf_opts, "_make_ticker", new=http_err_factory):
            with pytest.raises(YFPricesMissingError, match="status_code = 500"):
                await source.get_options_ohlcv("O:NVDA261211P00140000", interval="1day")

        # Unsupported interval raises ValueError.
        with pytest.raises(ValueError, match="Unsupported interval"):
            await source.get_options_ohlcv("O:NVDA261211P00140000", interval="4hour")

        # Network / timeout error propagates upward.
        err_ticker = _make_ticker_double(history_error=TimeoutError("yahoo timed out"))
        err_factory = create_autospec(yf_opts._make_ticker, return_value=err_ticker)
        with patch.object(yf_opts, "_make_ticker", new=err_factory):
            with pytest.raises(TimeoutError):
                await source.get_options_ohlcv("O:NVDA261211P00140000", interval="1day")

    @pytest.mark.asyncio
    async def test_non_options_methods_preserve_unconfigured_behavior(self):
        source = YFinanceOptionsMarketIntelSource()
        for name in (
            "get_options_chain",
            "get_options_ohlcv",
            "get_short_interest",
            "get_short_volume",
            "get_float_shares",
            "get_movers",
            "close",
        ):
            assert hasattr(MarketIntelSource, name)
            assert hasattr(source, name)

        assert await source.get_short_interest("NVDA") == []
        assert await source.get_short_volume("NVDA") == []
        assert await source.get_float_shares("NVDA") == {}
        with pytest.raises(RuntimeError, match="not available"):
            await source.get_movers("gainers")
        await source.close()


# ---------------------------------------------------------------------------
# Registry & shared source resolution under both configurations
# ---------------------------------------------------------------------------


class TestRegistryAndSourceSelection:
    def _reset(self):
        import src.data_client.registry as reg

        reg._financial_data_provider = None

    @pytest.mark.asyncio
    async def test_uses_yfinance_intel_when_langalpha_data_unconfigured(self):
        self._reset()
        try:
            with (
                patch("src.data_client.registry._fmp_available", autospec=True, return_value=False),
                patch(
                    "src.data_client.registry._langalpha_data_available",
                    autospec=True,
                    return_value=False,
                ),
                patch(
                    "src.data_client.registry._yfinance_available",
                    autospec=True,
                    return_value=True,
                ),
            ):
                provider = await get_financial_data_provider()

            assert isinstance(provider.intel, YFinanceOptionsMarketIntelSource)
        finally:
            self._reset()

    @pytest.mark.asyncio
    async def test_uses_langalpha_data_intel_when_configured(self):
        self._reset()
        client = create_autospec(LangAlphaDataClient, instance=True)
        from src.data_client.langalpha_data import get_langalpha_data_client

        client_factory = create_autospec(get_langalpha_data_client, return_value=client)
        try:
            with (
                patch("src.data_client.registry._fmp_available", autospec=True, return_value=False),
                patch(
                    "src.data_client.registry._langalpha_data_available",
                    autospec=True,
                    return_value=True,
                ),
                patch(
                    "src.data_client.registry._yfinance_available",
                    autospec=True,
                    return_value=True,
                ),
                patch(
                    "src.data_client.langalpha_data.get_langalpha_data_client",
                    new=client_factory,
                ),
            ):
                provider = await get_financial_data_provider()

            assert isinstance(provider.intel, RoutedMarketIntelSource)
            assert isinstance(provider.intel._default, LangAlphaDataMarketIntelSource)
        finally:
            self._reset()

    @pytest.mark.asyncio
    async def test_resolve_options_source_matches_deployment_config(self, monkeypatch):
        # Unconfigured -> fallback options source.
        monkeypatch.delenv("LANGALPHA_DATA_URL", raising=False)
        with (
            patch.object(opt_fb, "is_langalpha_data_configured", autospec=True, return_value=False),
            patch.object(opt_fb, "is_options_fallback_available", autospec=True, return_value=True),
        ):
            src = await opt_fb.resolve_options_source()
        assert isinstance(src, YFinanceOptionsMarketIntelSource)

        # Configured -> selects primary LangAlpha Data source (not fallback).
        primary = create_autospec(LangAlphaDataMarketIntelSource, instance=True)
        provider = FinancialDataProvider(intel=primary)
        provider_fn = create_autospec(get_financial_data_provider, return_value=provider)
        from src.data_client.langalpha_data import get_langalpha_data_mcp_client
        from src.data_client.langalpha_data.mcp_client import LangAlphaDataMCPClient

        mcp_client = create_autospec(LangAlphaDataMCPClient, instance=True)
        mcp_client.ensure.return_value = False
        mcp_factory = create_autospec(get_langalpha_data_mcp_client, return_value=mcp_client)
        with (
            patch.object(opt_fb, "is_langalpha_data_configured", autospec=True, return_value=True),
            patch("src.data_client.langalpha_data.get_langalpha_data_mcp_client", new=mcp_factory),
            patch("src.data_client.registry.get_financial_data_provider", new=provider_fn),
        ):
            chosen = await opt_fb.resolve_options_source()
        assert chosen is primary

    @pytest.mark.asyncio
    async def test_langalpha_mcp_adapter_selects_latest_expiration_and_closes(self):
        import httpx

        from src.data_client.langalpha_data import get_langalpha_data_mcp_client
        from src.data_client.langalpha_data.mcp_client import LangAlphaDataMCPClient

        http_resp = create_autospec(httpx.Response, instance=True)
        http_resp.json.return_value = {"results": [{"expiration_date": "2026-06-19"}]}
        mcp_client = create_autospec(LangAlphaDataMCPClient, instance=True)
        mcp_client.ensure.return_value = True
        mcp_client.request.return_value = http_resp
        mcp_factory = create_autospec(get_langalpha_data_mcp_client, return_value=mcp_client)

        with (
            patch.object(opt_fb, "is_langalpha_data_configured", autospec=True, return_value=True),
            patch("src.data_client.langalpha_data.get_langalpha_data_mcp_client", new=mcp_factory),
        ):
            adapter = await opt_fb.resolve_options_source()

        exp = await opt_fb.select_latest_expiration(
            adapter, "BRK.B", expiration_date_gte="2026-06-09", expiration_date_lte="2026-07-04"
        )
        assert exp == "2026-06-19"
        mcp_client.request.assert_awaited_once_with(
            "GET",
            "/api/v1/data/options/contracts",
            params={
                "underlying_ticker": "BRK.B",
                "sort": "expiration_date",
                "order": "desc",
                "limit": 1,
                "expiration_date.gte": "2026-06-09",
                "expiration_date.lte": "2026-07-04",
            },
        )
        await adapter.close()
        mcp_client.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_select_latest_expiration_picks_before_fetching_chain(self):
        # Primary source without get_options_expirations -> 1-row desc query.
        primary = create_autospec(LangAlphaDataMarketIntelSource, instance=True)
        primary.get_options_chain.return_value = {
            "results": [{"expiration_date": "2026-06-19"}]
        }
        exp = await opt_fb.select_latest_expiration(
            primary, "SPY", expiration_date_gte="2026-06-09", expiration_date_lte="2026-07-04"
        )
        assert exp == "2026-06-19"
        primary.get_options_chain.assert_awaited_once_with(
            "SPY",
            expiration_date_gte="2026-06-09",
            expiration_date_lte="2026-07-04",
            sort="expiration_date",
            order="desc",
            limit=1,
        )


# ---------------------------------------------------------------------------
# Direct tool (quotes.py) integration
# ---------------------------------------------------------------------------


class TestDirectQuotesToolIntegration:
    @pytest.mark.asyncio
    async def test_fetch_options_chain_renders_source_note_and_bid_ask(self):
        ticker = _make_ticker_double(
            expirations=("2026-12-11",),
            chains={"2026-12-11": _sample_chain()},
        )
        factory = create_autospec(yf_opts._make_ticker, return_value=ticker)
        provider = FinancialDataProvider(intel=YFinanceOptionsMarketIntelSource())
        provider_fn = create_autospec(get_financial_data_provider, return_value=provider)

        with (
            patch("src.tools.market_data.quotes.get_financial_data_provider", new=provider_fn),
            patch.object(yf_opts, "_make_ticker", new=factory),
        ):
            content, artifact = await fetch_options_chain(
                "NVDA", contract_type="put", expiration_date_gte="2026-12-11"
            )

        assert f"**Price note:** {OPTIONS_DELAY_NOTE}" in content
        assert "**Prices:**" not in content
        assert "| Bid | Ask | Close |" in content
        assert "| $4.00 | $4.20 | $4.10 |" in content
        assert artifact["type"] == "options_chain"
        assert len(artifact["results"]) == 1
        assert artifact["results"][0]["ticker"] == "O:NVDA261211P00140000"
        assert artifact["results"][0]["bid"] == 4.00
        assert artifact["results"][0]["ask"] == 4.20

    @pytest.mark.asyncio
    async def test_bid_ask_columns_ignore_snapshot_last_quote_when_contracts_lack_bid_ask(self):
        """Configured LangAlpha Data snapshots carry last_quote.bid/ask, but contracts
        do not — table must keep its original 11 columns unchanged."""
        intel = create_autospec(LangAlphaDataMarketIntelSource, instance=True)
        intel.get_options_chain.return_value = {
            "results": [
                {
                    "ticker": "O:NVDA261211P00140000",
                    "contract_type": "put",
                    "strike_price": 140.0,
                    "expiration_date": "2026-12-11",
                }
            ],
        }
        intel.get_options_snapshot.return_value = [
            {
                "ticker": "O:NVDA261211P00140000",
                "session": {"close": 4.10, "volume": 100},
                "last_quote": {"bid": 4.00, "ask": 4.20, "midpoint": 4.10},
                "greeks": {"delta": -0.45},
                "implied_volatility": 0.50,
                "open_interest": 2000,
            }
        ]
        provider = FinancialDataProvider(intel=intel)
        provider_fn = create_autospec(get_financial_data_provider, return_value=provider)

        with patch("src.tools.market_data.quotes.get_financial_data_provider", new=provider_fn):
            content_without, _ = await fetch_options_chain("NVDA")

        assert "**Price note:**" not in content_without
        assert "| Bid | Ask |" not in content_without
        assert "| Ticker | Type | Strike | Expiry | Close |" in content_without

        # When contract rows themselves carry bid/ask + source_note: renders Bid/Ask + **Price note:**.
        intel.get_options_chain.return_value = {
            "results": [
                {
                    "ticker": "O:NVDA261211P00140000",
                    "contract_type": "put",
                    "strike_price": 140.0,
                    "expiration_date": "2026-12-11",
                    "bid": 4.00,
                    "ask": 4.20,
                }
            ],
            "source_note": "延迟报价，约 15 分钟，成交以券商为准",
        }
        with patch("src.tools.market_data.quotes.get_financial_data_provider", new=provider_fn):
            content_with, _ = await fetch_options_chain("NVDA")

        assert "**Price note:** 延迟报价，约 15 分钟，成交以券商为准" in content_with
        assert "| Bid | Ask | Close |" in content_with
        assert "| $4.00 | $4.20 | $4.10 |" in content_with
        assert "| -0.45 |" in content_with

    @pytest.mark.asyncio
    async def test_fetch_market_movers_still_reports_unavailable(self):
        provider = FinancialDataProvider(intel=YFinanceOptionsMarketIntelSource())
        provider_fn = create_autospec(get_financial_data_provider, return_value=provider)
        with patch("src.tools.market_data.quotes.get_financial_data_provider", new=provider_fn):
            content, artifact = await fetch_market_movers("gainers")

        assert "not available" in content
        assert artifact["results"] == []
        assert "error" in artifact


# ---------------------------------------------------------------------------
# Sandbox options MCP server fallback (options_mcp_server.py)
# ---------------------------------------------------------------------------


class TestOptionsMcpServerFallback:
    @pytest.mark.asyncio
    async def test_mcp_chain_falls_back_when_unconfigured(self):
        import data_client.options_fallback as mcp_opt_fb
        import data_client.yfinance_options as mcp_yf_opts
        import plugins.langalpha_market_data.options_mcp_server as mod

        ticker = _make_ticker_double(
            expirations=("2026-12-11",),
            chains={"2026-12-11": _sample_chain()},
        )
        factory = create_autospec(mcp_yf_opts._make_ticker, return_value=ticker)
        ensure = create_autospec(mod._langalpha_data.ensure, return_value=False)

        with (
            patch.object(mod._langalpha_data, "ensure", new=ensure),
            patch.object(
                mcp_opt_fb, "is_langalpha_data_configured", autospec=True, return_value=False
            ),
            patch.object(mcp_yf_opts, "_make_ticker", new=factory),
        ):
            result = await mod.get_options_chain("NVDA", contract_type="put")

        assert "error" not in result
        assert result["source"] == "yfinance"
        assert result["source_note"] == OPTIONS_DELAY_NOTE
        assert "note" not in result
        assert result["symbol"] == "NVDA"
        assert result["currency"] == "USD"
        assert result["count"] == 1
        assert result["data"][0]["ticker"] == "O:NVDA261211P00140000"

    @pytest.mark.asyncio
    async def test_mcp_keeps_client_unavailable_when_langalpha_configured_but_token_unready(
        self, monkeypatch
    ):
        import plugins.langalpha_market_data.options_mcp_server as mod

        monkeypatch.setenv("LANGALPHA_DATA_URL", "https://data.example.test")
        ensure = create_autospec(mod._langalpha_data.ensure, return_value=False)

        with patch.object(mod._langalpha_data, "ensure", new=ensure):
            chain_res = await mod.get_options_chain("NVDA")
            prices_res = await mod.get_options_prices(
                "O:NVDA261211P00140000", "2026-12-08", "2026-12-11"
            )
            snap_res = await mod.get_options_snapshot("O:NVDA261211P00140000")

        assert chain_res["error"] == "client_unavailable"
        assert prices_res["error"] == "client_unavailable"
        assert snap_res["error"] == "client_unavailable"

    @pytest.mark.asyncio
    async def test_mcp_snapshot_success_and_partial_failure_listing(self):
        import data_client.options_fallback as mcp_opt_fb
        import data_client.yfinance_options as mcp_yf_opts
        import plugins.langalpha_market_data.options_mcp_server as mod

        ticker = _make_ticker_double(
            expirations=("2026-12-11", "2026-12-18"),
            chains={
                "2026-12-11": _sample_chain(),
                "2026-12-18": RuntimeError("yahoo 503"),
            },
        )
        factory = create_autospec(mcp_yf_opts._make_ticker, return_value=ticker)
        ensure = create_autospec(mod._langalpha_data.ensure, return_value=False)

        with (
            patch.object(mod._langalpha_data, "ensure", new=ensure),
            patch.object(
                mcp_opt_fb, "is_langalpha_data_configured", autospec=True, return_value=False
            ),
            patch.object(mcp_yf_opts, "_make_ticker", new=factory),
        ):
            result = await mod.get_options_snapshot(
                "O:NVDA261211P00140000,O:NVDA261218P00140000"
            )

        assert "error" not in result
        assert result["source"] == "yfinance"
        assert result["source_note"] == OPTIONS_DELAY_NOTE
        assert "note" not in result
        assert result["count"] == 1
        assert result["data"][0]["ticker"] == "O:NVDA261211P00140000"
        assert result["data"][0]["session"]["last_updated"] == "2026-12-10 15:15:00"
        # Failed contract explicitly reported in `errors`.
        assert len(result["errors"]) == 1
        assert result["errors"][0]["error"] == "upstream_error"
        assert result["errors"][0]["ticker"] == "O:NVDA261218P00140000"

    @pytest.mark.asyncio
    async def test_mcp_prices_returns_empty_not_synthetic_and_rejects_4hour(self):
        import data_client.options_fallback as mcp_opt_fb
        import data_client.yfinance_options as mcp_yf_opts
        import plugins.langalpha_market_data.options_mcp_server as mod

        ticker = _make_ticker_double(
            expirations=("2026-12-11",),
            chains={"2026-12-11": _sample_chain()},
            history_df=pd.DataFrame(),
        )
        factory = create_autospec(mcp_yf_opts._make_ticker, return_value=ticker)
        ensure = create_autospec(mod._langalpha_data.ensure, return_value=False)

        with (
            patch.object(mod._langalpha_data, "ensure", new=ensure),
            patch.object(
                mcp_opt_fb, "is_langalpha_data_configured", autospec=True, return_value=False
            ),
            patch.object(mcp_yf_opts, "_make_ticker", new=factory),
        ):
            empty_res = await mod.get_options_prices(
                "O:NVDA261211P00140000", "2026-12-08", "2026-12-11", interval="1day"
            )
            unsupported = await mod.get_options_prices(
                "O:NVDA261211P00140000", "2026-12-08", "2026-12-11", interval="4hour"
            )

        # Empty history returns count=0 (never fabricates a bar from snapshot).
        assert "error" not in empty_res
        assert empty_res["count"] == 0
        assert empty_res["data"] == []
        assert empty_res["source_note"] == OPTIONS_DELAY_NOTE
        assert "note" not in empty_res
        # Unsupported interval explicitly returns unsupported_interval with supported list.
        assert unsupported["error"] == "unsupported_interval"
        assert "1day" in unsupported["supported"]
        assert "4hour" not in unsupported["supported"]

    @pytest.mark.asyncio
    async def test_mcp_all_three_tools_return_error_on_upstream_exception(self):
        import data_client.options_fallback as mcp_opt_fb
        import data_client.yfinance_options as mcp_yf_opts
        import plugins.langalpha_market_data.options_mcp_server as mod

        chain_err_ticker = _make_ticker_double(
            expirations=("2026-12-11",),
            chains={"2026-12-11": json.JSONDecodeError("bad", "", 0)},
            history_error=YFRateLimitError(),
        )
        factory = create_autospec(mcp_yf_opts._make_ticker, return_value=chain_err_ticker)
        ensure = create_autospec(mod._langalpha_data.ensure, return_value=False)

        with (
            patch.object(mod._langalpha_data, "ensure", new=ensure),
            patch.object(
                mcp_opt_fb, "is_langalpha_data_configured", autospec=True, return_value=False
            ),
            patch.object(mcp_yf_opts, "_make_ticker", new=factory),
        ):
            chain_err = await mod.get_options_chain("NVDA")
            snap_err = await mod.get_options_snapshot("O:NVDA261211P00140000")
            prices_err = await mod.get_options_prices(
                "O:NVDA261211P00140000", "2026-12-08", "2026-12-11", interval="1day"
            )

        assert chain_err["error"] == "upstream_error"
        assert "count" not in chain_err
        assert snap_err["error"] == "upstream_error"
        assert "count" not in snap_err
        assert prices_err["error"] == "rate_limited"
        assert "count" not in prices_err

        # YFPricesMissingError with Yahoo HTTP status_code also returns error, not count: 0.
        http_err_ticker = _make_ticker_double(
            history_error=YFPricesMissingError("NVDA261211P00140000", "(Yahoo status_code = 502)")
        )
        http_factory = create_autospec(mcp_yf_opts._make_ticker, return_value=http_err_ticker)
        with (
            patch.object(mod._langalpha_data, "ensure", new=ensure),
            patch.object(
                mcp_opt_fb, "is_langalpha_data_configured", autospec=True, return_value=False
            ),
            patch.object(mcp_yf_opts, "_make_ticker", new=http_factory),
        ):
            prices_http_err = await mod.get_options_prices(
                "O:NVDA261211P00140000", "2026-12-08", "2026-12-11", interval="1day"
            )
        assert prices_http_err["error"] == "upstream_error"
        assert "count" not in prices_http_err
