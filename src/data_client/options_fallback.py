"""Vendor-agnostic options fallback facade, source resolver, and table helper.

Single entrypoint shared by:
- ``src/data_client/registry.py`` (backend ``MarketIntelSource`` fallback)
- ``src/tools/market_data/quotes.py`` (``source_note`` capture + Bid/Ask column splice)
- ``plugins/langalpha_market_data/options_mcp_server.py`` (MCP fallback using ``_envelope``)
- ``plugins/dalton/skills/dalton-option-put-skew/scripts/option_skew.py`` (source + expiry)

Mirrored into every sandbox automatically via ``_SANDBOX_INTERNAL_PACKAGES["data_client"]``.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone as _tz
from typing import Any

from market_protocol import to_canonical
from market_protocol.calendars import get_calendar

from . import registry as _registry
from .base import MarketIntelSource
from .langalpha_data.option_snapshots import snapshot_row
from .normalize import listing_currency
from .yfinance_options import (
    OPTIONS_DELAY_NOTE,
    YF_OPTION_INTERVAL_MAP,
    YFINANCE_OPTIONS_SOURCE,
    YFinanceOptionsMarketIntelSource,
    is_rate_limit_error,
    parse_occ_ticker,
)


# ---------------------------------------------------------------------------
# Availability & source selection (single source of truth)
# ---------------------------------------------------------------------------


def is_langalpha_data_configured() -> bool:
    """Whether LangAlpha Data is configured in this deployment (host or sandbox).

    Uses ``registry._langalpha_data_available()`` on the host and also inspects
    ``LANGALPHA_DATA_URL`` plus the sandbox token file's URL keys so a configured
    deployment whose sandbox token is not ready yet is never mistaken for
    unconfigured.
    """
    if (os.getenv("LANGALPHA_DATA_URL") or "").strip():
        return True
    try:
        from .registry import _langalpha_data_available

        if _langalpha_data_available():
            return True
    except ModuleNotFoundError:
        pass
    try:
        from .langalpha_data.mcp_client import _load_tokens

        tokens = _load_tokens()
        if tokens.get("langalpha_data_url") or tokens.get("ginlix_data_url"):
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def is_options_fallback_available() -> bool:
    """Whether the fallback options datasource is available in this runtime."""
    return _registry._yfinance_available()


def build_options_fallback_intel() -> MarketIntelSource | None:
    """Build the fallback ``MarketIntelSource`` when available, else ``None``."""
    return YFinanceOptionsMarketIntelSource() if is_options_fallback_available() else None


class _LangAlphaMcpOptionsAdapter:
    """Minimal ``MarketIntelSource`` view over ``LangAlphaDataMCPClient`` for sandbox scripts."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def get_options_expirations(
        self,
        underlying: str,
        *,
        expiration_date_gte: str | None = None,
        expiration_date_lte: str | None = None,
    ) -> list[str]:
        from .langalpha_data.symbols import stock_ticker

        params: dict[str, Any] = {
            "underlying_ticker": stock_ticker(underlying),
            "sort": "expiration_date",
            "order": "desc",
            "limit": 1,
        }
        if expiration_date_gte:
            params["expiration_date.gte"] = expiration_date_gte
        if expiration_date_lte:
            params["expiration_date.lte"] = expiration_date_lte
        resp = await self._client.request("GET", "/api/v1/data/options/contracts", params=params)
        resp.raise_for_status()
        rows = (resp.json() or {}).get("results") or []
        exp = rows[0].get("expiration_date") if rows else None
        return [exp] if exp else []

    async def get_options_chain(
        self, underlying: str, user_id: str | None = None, **filters: Any
    ) -> dict[str, Any]:
        del user_id
        exact = filters.get("expiration_date")
        result = await self._client.fetch_options_chain(
            underlying,
            contract_type=filters.get("contract_type"),
            expiration_date_gte=exact or filters.get("expiration_date_gte"),
            expiration_date_lte=exact or filters.get("expiration_date_lte"),
            strike_price_gte=filters.get("strike_price_gte"),
            strike_price_lte=filters.get("strike_price_lte"),
            limit=int(filters.get("limit", 50)),
        )
        if "error" in result:
            raise RuntimeError(result["error"])
        return result

    async def get_options_snapshot(
        self, tickers: list[str], user_id: str | None = None
    ) -> list[dict[str, Any]]:
        del user_id
        result = await self._client.fetch_options_snapshot(tickers)
        if "error" in result:
            raise RuntimeError(result["error"])
        return result.get("data", [])

    async def close(self) -> None:
        await self._client.close()


async def resolve_options_source() -> Any | None:
    """Resolve the active options source using the same precedence as the tools.

    - When LangAlpha Data is configured: uses the sandbox MCP client if its
      token is loaded, otherwise the backend ``FinancialDataProvider.intel``.
    - When LangAlpha Data is not configured: uses ``build_options_fallback_intel()``.
    """
    if not is_langalpha_data_configured():
        return build_options_fallback_intel()

    from .langalpha_data import get_langalpha_data_mcp_client

    mcp_client = get_langalpha_data_mcp_client()
    if await mcp_client.ensure():
        return _LangAlphaMcpOptionsAdapter(mcp_client)

    try:
        from .registry import get_financial_data_provider

        provider = await get_financial_data_provider()
        return provider.intel
    except ModuleNotFoundError:
        return None


async def select_latest_expiration(
    source: Any,
    underlying: str,
    *,
    expiration_date_gte: str,
    expiration_date_lte: str,
) -> str | None:
    """Pick the latest expiration date inside ``[gte, lte]`` before fetching contracts.

    Uses ``source.get_options_expirations`` when offered (single lightweight call),
    else asks for 1 contract sorted descending by expiration date.
    """
    list_exps = getattr(source, "get_options_expirations", None)
    if callable(list_exps):
        exps = await list_exps(
            underlying,
            expiration_date_gte=expiration_date_gte,
            expiration_date_lte=expiration_date_lte,
        )
        return exps[-1] if exps else None

    page = await source.get_options_chain(
        underlying,
        expiration_date_gte=expiration_date_gte,
        expiration_date_lte=expiration_date_lte,
        sort="expiration_date",
        order="desc",
        limit=1,
    )
    rows = page.get("results") or []
    return rows[0].get("expiration_date") if rows else None


# ---------------------------------------------------------------------------
# Direct tool helpers (quotes.py): source_note capture + Bid/Ask column splice
# ---------------------------------------------------------------------------


def track_source_note(
    fetch_page: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
) -> tuple[Callable[[dict[str, Any]], Awaitable[dict[str, Any]]], Callable[[], str | None]]:
    """Wrap a paginated ``fetch_page`` callback to capture the first ``source_note``."""
    captured: list[str] = []

    async def _wrapped(params: dict[str, Any]) -> dict[str, Any]:
        page = await fetch_page(params)
        if not captured and isinstance(note := page.get("source_note"), str) and note:
            captured.append(note)
        return page

    return _wrapped, (lambda: captured[0] if captured else None)


def has_bid_ask_quotes(contracts: list[dict[str, Any]]) -> bool:
    """Whether any contract row itself carries a non-None ``bid`` or ``ask``."""
    return any(c.get("bid") is not None or c.get("ask") is not None for c in contracts)


def format_options_table(
    contracts: list[dict[str, Any]],
    snapshot_map: dict[str, dict[str, Any]],
    cur: Any,
    fmt_price: Callable[[Any, Any], str],
    row_fn: Callable[[dict[str, Any], dict[str, Any], Any], str],
) -> list[str] | None:
    """Splice ``Bid | Ask`` into ``row_fn``'s standard table when contracts carry quotes.

    Returns ``None`` when no contract row carries ``bid``/``ask`` so the caller
    renders its upstream table untouched. Reuses ``row_fn`` (``quotes._chain_row``)
    for all 11 standard columns so row formatting has a single implementation.
    """
    if not has_bid_ask_quotes(contracts):
        return None

    lines = [
        "| Ticker | Type | Strike | Expiry | Bid | Ask | Close | Chg% | Volume | Updated"
        " | IV | Delta | OI |",
        "|--------|------|--------|--------|-----|-----|-------|------|--------|---------"
        "|----|-------|----|",
    ]
    for c in contracts:
        snap = snapshot_map.get(c.get("ticker", "")) or {}
        effective_snap = dict(snap)
        session = dict(snap.get("session") or {})
        if session.get("close") is None and c.get("last_price") is not None:
            session["close"] = c["last_price"]
        if session.get("volume") is None and c.get("volume") is not None:
            session["volume"] = c["volume"]
        if session:
            effective_snap["session"] = session
        if effective_snap.get("implied_volatility") is None and c.get("implied_volatility") is not None:
            effective_snap["implied_volatility"] = c["implied_volatility"]
        if effective_snap.get("open_interest") is None and c.get("open_interest") is not None:
            effective_snap["open_interest"] = c["open_interest"]

        base_cells = [cell.strip() for cell in row_fn(c, effective_snap, cur).strip().strip("|").split("|")]
        quote = snap.get("last_quote") or {}
        bid = c.get("bid") if c.get("bid") is not None else quote.get("bid")
        ask = c.get("ask") if c.get("ask") is not None else quote.get("ask")
        bid_cell = fmt_price(bid, cur) if bid is not None else "—"
        ask_cell = fmt_price(ask, cur) if ask is not None else "—"
        cells = [*base_cells[:4], bid_cell, ask_cell, *base_cells[4:]]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


# ---------------------------------------------------------------------------
# Sandbox MCP server fallback (uses _envelope's make_response / make_error)
# ---------------------------------------------------------------------------


def _underlying_currency_tz(options_ticker: str) -> tuple[str | None, str | None]:
    parsed = parse_occ_ticker(options_ticker)
    if not parsed:
        return None, None
    try:
        ref = to_canonical(parsed[0])
        return listing_currency(ref), ref.tz
    except Exception:  # noqa: BLE001
        return None, None


class OptionsMcpFallback:
    """MCP fallback adapter delegating response/error envelopes to ``_envelope``."""

    def __init__(
        self,
        make_response: Callable[..., dict[str, Any]],
        make_error: Callable[..., dict[str, Any]],
        error_from_exception: Callable[..., dict[str, Any]],
    ) -> None:
        self._make_response = make_response
        self._make_error = make_error
        self._error_from_exception = error_from_exception

    def _ready(self) -> YFinanceOptionsMarketIntelSource | None:
        if is_langalpha_data_configured() or not is_options_fallback_available():
            return None
        return YFinanceOptionsMarketIntelSource()

    def _error_for_exc(
        self, exc: Exception, fallback_detail: str, **context: Any
    ) -> dict[str, Any]:
        if is_rate_limit_error(exc):
            return self._make_error("rate_limited", fallback_detail, **context)
        return self._error_from_exception(exc, fallback_detail, **context)

    async def chain(
        self,
        underlying_ticker: str,
        display: str,
        currency: str | None,
        timezone: str | None,
        *,
        contract_type: str | None = None,
        expiration_date_gte: str | None = None,
        expiration_date_lte: str | None = None,
        strike_price_gte: float | None = None,
        strike_price_lte: float | None = None,
        limit: int = 50,
    ) -> dict[str, Any] | None:
        source = self._ready()
        if source is None:
            return None
        try:
            result = await source.get_options_chain(
                underlying_ticker,
                contract_type=contract_type,
                expiration_date_gte=expiration_date_gte,
                expiration_date_lte=expiration_date_lte,
                strike_price_gte=strike_price_gte,
                strike_price_lte=strike_price_lte,
                limit=limit,
            )
        except Exception as exc:  # noqa: BLE001
            return self._error_for_exc(exc, "Options chain fetch failed.", symbol=display)
        return self._make_response(
            result.get("results", []),
            source=YFINANCE_OPTIONS_SOURCE,
            symbol=display,
            currency=currency,
            timezone=timezone,
            truncated=bool(result.get("truncated", False)),
            underlying_ticker=display,
            source_note=result.get("source_note", OPTIONS_DELAY_NOTE),
        )

    async def prices(
        self,
        options_ticker: str,
        from_date: str,
        to_date: str,
        interval: str,
        currency: str | None,
        timezone: str | None,
    ) -> dict[str, Any] | None:
        source = self._ready()
        if source is None:
            return None
        if interval not in YF_OPTION_INTERVAL_MAP:
            return self._make_error(
                "unsupported_interval",
                f"Use one of the supported intervals for this options source (got {interval!r}).",
                symbol=options_ticker,
                interval=interval,
                supported=sorted(YF_OPTION_INTERVAL_MAP),
            )
        try:
            bars = await source.get_options_ohlcv(
                options_ticker, from_date=from_date, to_date=to_date, interval=interval
            )
        except Exception as exc:  # noqa: BLE001
            return self._error_for_exc(
                exc, "Options prices fetch failed.", symbol=options_ticker, interval=interval
            )
        return self._make_response(
            bars,
            source=YFINANCE_OPTIONS_SOURCE,
            symbol=options_ticker,
            interval=interval,
            currency=currency,
            timezone=timezone,
            source_note=OPTIONS_DELAY_NOTE,
        )

    async def snapshot(
        self,
        tickers: list[str],
        raw_tickers: str,
    ) -> dict[str, Any] | None:
        source = self._ready()
        if source is None:
            return None
        contexts = [_underlying_currency_tz(t) for t in tickers]
        currencies = {c for (c, _tz_name) in contexts if c}
        timezones = {tz_name for (_c, tz_name) in contexts if tz_name}
        currency = next(iter(currencies)) if len(currencies) == 1 else None
        timezone = next(iter(timezones)) if len(timezones) == 1 else None

        try:
            raw_rows, failed = await source.get_options_snapshot_with_errors(tickers)
        except Exception as exc:  # noqa: BLE001
            return self._error_for_exc(exc, "Options snapshot fetch failed.", tickers=raw_tickers)

        if not raw_rows and failed:
            return self._error_for_exc(
                failed[0][1], "Options snapshot fetch failed.", tickers=raw_tickers
            )

        await asyncio.to_thread(get_calendar, "XNYS")
        now = datetime.now(_tz.utc)
        rows = [snapshot_row(row, now) for row in raw_rows]
        extra: dict[str, Any] = {"source_note": OPTIONS_DELAY_NOTE}
        if failed:
            extra["errors"] = [
                self._error_for_exc(exc, "Options snapshot fetch failed.", ticker=occ)
                for occ, exc in failed
            ]
        return self._make_response(
            rows,
            source=YFINANCE_OPTIONS_SOURCE,
            currency=currency,
            timezone=timezone,
            **extra,
        )


def make_options_mcp_fallback(
    make_response: Callable[..., dict[str, Any]],
    make_error: Callable[..., dict[str, Any]],
    error_from_exception: Callable[..., dict[str, Any]],
) -> OptionsMcpFallback:
    """Bind the MCP server's envelope helpers to the options fallback adapter."""
    return OptionsMcpFallback(make_response, make_error, error_from_exception)
