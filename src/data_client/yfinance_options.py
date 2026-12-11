"""yfinance-backed options fallback for MarketIntelSource.

Lives under ``src/data_client/`` because ``_SANDBOX_INTERNAL_PACKAGES`` mirrors
``src/data_client`` into every sandbox automatically. Shared by the backend's
direct ``get_options_chain`` tool (via ``registry.py``), the sandbox
``options_mcp_server.py`` (via ``options_fallback.py``), and skill scripts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import warnings
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone as _tz
from typing import Any
from zoneinfo import ZoneInfo

from market_protocol import AssetClass, to_canonical

from .base import MoverRow
from .yfinance.yahoo import yahoo_symbol

logger = logging.getLogger(__name__)

YFINANCE_OPTIONS_SOURCE = "yfinance"
OPTIONS_DELAY_NOTE = "延迟报价，约 15 分钟，成交以券商为准"

_ET = ZoneInfo("America/New_York")

# OCC contract symbol: optional "O:" prefix + root + YYMMDD + C|P + 8-digit strike (*1000).
_OCC_RE = re.compile(r"^(?:O:)?([A-Z0-9.]+?)(\d{2})(\d{2})(\d{2})([CP])(\d{8})$")

# Canonical interval → yfinance history() interval. "4hour" has no yfinance interval.
YF_OPTION_INTERVAL_MAP: dict[str, str] = {
    "1min": "1m",
    "5min": "5m",
    "15min": "15m",
    "30min": "30m",
    "1hour": "1h",
    "1day": "1d",
    "1week": "1wk",
    "1month": "1mo",
}

_INTRADAY_INTERVALS = frozenset({"1min", "5min", "15min", "30min", "1hour"})

_MARKET_STATE_MAP: dict[str, str] = {
    "REGULAR": "open",
    "PRE": "early_trading",
    "PREPRE": "early_trading",
    "POST": "late_trading",
    "POSTPOST": "late_trading",
    "CLOSED": "closed",
}


# ---------------------------------------------------------------------------
# Ticker & error classification helpers
# ---------------------------------------------------------------------------


def _make_ticker(symbol: str) -> Any:
    """Construct a yfinance Ticker for *symbol* (seam for autospec in tests)."""
    import yfinance as yf

    return yf.Ticker(symbol)


def _yahoo_underlying(underlying: str) -> str:
    """Convert an underlying ticker (incl. indices like ``^GSPC`` / ``GSPC``) via ``yahoo_symbol``."""
    cleaned = (underlying or "").strip().upper()
    if not cleaned:
        return cleaned
    is_index = False
    try:
        ref = to_canonical(cleaned)
        is_index = ref.asset_class is AssetClass.INDEX
    except ValueError:
        is_index = cleaned.startswith("^")
    return yahoo_symbol(cleaned, is_index=is_index)


def _is_missing_expiration_error(exc: BaseException) -> bool:
    """True only for yfinance's exact missing-expiration ValueError (never JSONDecodeError)."""
    return (
        type(exc) is ValueError
        and not isinstance(exc, json.JSONDecodeError)
        and "cannot be found" in str(exc)
    )


def _is_ticker_missing_error(exc: BaseException) -> bool:
    """True only when yfinance reports missing prices, NOT HTTP/status_code failures."""
    try:
        from yfinance.exceptions import YFTickerMissingError
    except ImportError:
        return False
    if not isinstance(exc, YFTickerMissingError):
        return False
    if getattr(exc, "status_code", None) is not None or "status_code" in str(exc):
        return False
    return True


def is_rate_limit_error(exc: BaseException) -> bool:
    """True when yfinance reports HTTP 429 / rate limiting."""
    if "status_code = 429" in str(exc) or getattr(exc, "status_code", None) == 429:
        return True
    try:
        from yfinance.exceptions import YFRateLimitError

        return isinstance(exc, YFRateLimitError)
    except ImportError:
        return False


def to_occ_ticker(contract_symbol: str) -> str:
    """Convert a yfinance contract symbol to ``O:``-prefixed OCC format.

    ``NVDA261211P00140000`` → ``O:NVDA261211P00140000``.
    """
    cleaned = (contract_symbol or "").strip().upper()
    if not cleaned:
        return ""
    return cleaned if cleaned.startswith("O:") else f"O:{cleaned}"


def to_yfinance_contract_symbol(options_ticker: str) -> str:
    """Convert an OCC contract ticker to yfinance's unprefixed contract symbol.

    ``O:NVDA261211P00140000`` → ``NVDA261211P00140000``.
    """
    cleaned = (options_ticker or "").strip().upper()
    return cleaned[2:] if cleaned.startswith("O:") else cleaned


def parse_occ_ticker(options_ticker: str) -> tuple[str, str, str, float] | None:
    """Parse ``[O:]<ROOT><YYMMDD><C|P><strike*1000>`` into ``(root, expiry, type, strike)``."""
    cleaned = (options_ticker or "").strip().upper()
    match = _OCC_RE.match(cleaned)
    if not match:
        return None
    root, yy, mm, dd, cp, strike_raw = match.groups()
    try:
        expiry = date(2000 + int(yy), int(mm), int(dd)).isoformat()
    except ValueError:
        return None
    contract_type = "call" if cp == "C" else "put"
    strike_price = int(strike_raw) / 1000.0
    return root, expiry, contract_type, strike_price


# ---------------------------------------------------------------------------
# Scalar cleaning
# ---------------------------------------------------------------------------


def _is_missing(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return True
    if type(val).__name__ in ("NAType", "NaTType"):
        return True
    return False


def _clean_float(val: Any) -> float | None:
    if _is_missing(val) or isinstance(val, bool):
        return None
    if hasattr(val, "item"):
        val = val.item()
        if _is_missing(val) or isinstance(val, bool):
            return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _clean_int(val: Any) -> int | None:
    f = _clean_float(val)
    return int(f) if f is not None else None


def _clean_shares_per_contract(val: Any) -> int | None:
    if _is_missing(val):
        return None
    if isinstance(val, str):
        if val.strip().upper() == "REGULAR":
            return 100
        try:
            return int(val.strip())
        except ValueError:
            return None
    return _clean_int(val)


def _timestamp_to_ns(val: Any) -> int | None:
    """Convert a pandas Timestamp / datetime / Unix seconds value to Unix ns."""
    if _is_missing(val):
        return None
    if isinstance(val, datetime):
        dt = val if val.tzinfo is not None else val.replace(tzinfo=_tz.utc)
        return int(dt.timestamp() * 1_000_000_000)
    f = _clean_float(val)
    if f is None or f <= 0:
        return None
    if f > 1e15:
        return int(f)
    if f > 1e11:
        return int(f * 1_000_000)
    return int(f * 1_000_000_000)


def _df_to_records(df: Any) -> list[dict[str, Any]]:
    if df is None:
        return []
    if getattr(df, "empty", None) is True:
        return []
    to_dict = getattr(df, "to_dict", None)
    if callable(to_dict):
        return to_dict("records")
    if isinstance(df, list):
        return df
    return []


# ---------------------------------------------------------------------------
# Row mapping: yfinance DataFrame row -> contract / snapshot
# ---------------------------------------------------------------------------


def _map_contract_row(
    row: dict[str, Any],
    *,
    underlying: str,
    expiration_date: str,
    contract_type: str,
) -> dict[str, Any]:
    raw_sym = row.get("contractSymbol")
    occ = to_occ_ticker(str(raw_sym)) if raw_sym and not _is_missing(raw_sym) else ""
    return {
        "ticker": occ,
        "underlying_ticker": underlying,
        "contract_type": contract_type,
        "expiration_date": expiration_date,
        "strike_price": _clean_float(row.get("strike")),
        "shares_per_contract": _clean_shares_per_contract(row.get("contractSize")),
        "exercise_style": None,
        "primary_exchange": None,
        "bid": _clean_float(row.get("bid")),
        "ask": _clean_float(row.get("ask")),
        "last_price": _clean_float(row.get("lastPrice")),
        "volume": _clean_int(row.get("volume")),
        "open_interest": _clean_int(row.get("openInterest")),
        "implied_volatility": _clean_float(row.get("impliedVolatility")),
    }


def _map_snapshot_row(
    row: dict[str, Any],
    *,
    underlying: str,
    expiration_date: str,
    contract_type: str,
    underlying_meta: dict[str, Any] | None,
) -> dict[str, Any]:
    raw_sym = row.get("contractSymbol")
    occ = to_occ_ticker(str(raw_sym)) if raw_sym and not _is_missing(raw_sym) else ""
    strike = _clean_float(row.get("strike"))
    bid = _clean_float(row.get("bid"))
    ask = _clean_float(row.get("ask"))
    last_price = _clean_float(row.get("lastPrice"))
    change = _clean_float(row.get("change"))
    change_percent = _clean_float(row.get("percentChange"))
    volume = _clean_int(row.get("volume"))
    open_interest = _clean_int(row.get("openInterest"))
    iv = _clean_float(row.get("impliedVolatility"))
    last_updated_ns = _timestamp_to_ns(row.get("lastTradeDate"))

    midpoint = (
        round((bid + ask) / 2.0, 6)
        if bid is not None and ask is not None and bid > 0 and ask > 0
        else None
    )

    market_status: str | None = None
    underlying_asset: dict[str, Any] | None = None
    if isinstance(underlying_meta, dict):
        raw_state = str(underlying_meta.get("marketState") or "").upper()
        market_status = _MARKET_STATE_MAP.get(raw_state)
        spot = _clean_float(underlying_meta.get("regularMarketPrice"))
        if spot is not None:
            underlying_asset = {
                "ticker": underlying,
                "price": spot,
                "timeframe": "DELAYED",
            }

    strike_label = f"{strike:g}" if strike is not None else "?"
    # timeframe feeds the stale check; the user-facing delay wording comes from source_note only.
    session: dict[str, Any] = {
        "close": last_price,
        "change": change,
        "change_percent": change_percent,
        "volume": volume,
        "timeframe": "DELAYED",
    }
    if last_updated_ns is not None:
        session["last_updated"] = last_updated_ns

    return {
        "ticker": occ,
        "name": f"{underlying} {expiration_date} {contract_type.upper()} {strike_label}",
        "market_status": market_status,
        "session": session,
        "last_quote": {
            "bid": bid,
            "ask": ask,
            "midpoint": midpoint,
            "timeframe": "DELAYED",
        },
        "last_trade": {
            "price": last_price,
            "timeframe": "DELAYED",
        },
        "greeks": None,
        "implied_volatility": iv,
        "open_interest": open_interest,
        "underlying_asset": underlying_asset,
        "source": YFINANCE_OPTIONS_SOURCE,
        "source_note": OPTIONS_DELAY_NOTE,
    }


# ---------------------------------------------------------------------------
# Synchronous yfinance fetchers (executed via asyncio.to_thread)
# ---------------------------------------------------------------------------


def _fetch_expirations_sync(
    underlying: str,
    *,
    expiration_date_gte: str | None = None,
    expiration_date_lte: str | None = None,
) -> list[str]:
    display_underlying = (underlying or "").strip().upper()
    if not display_underlying:
        return []
    ticker = _make_ticker(_yahoo_underlying(display_underlying))
    raw_expirations = getattr(ticker, "options", None) or ()
    expirations = sorted(str(e) for e in raw_expirations if e)
    if expiration_date_gte:
        expirations = [e for e in expirations if e >= expiration_date_gte]
    if expiration_date_lte:
        expirations = [e for e in expirations if e <= expiration_date_lte]
    return expirations


def _fetch_chain_sync(
    underlying: str,
    *,
    contract_type: str | None = None,
    expiration_date: str | None = None,
    expiration_date_gte: str | None = None,
    expiration_date_lte: str | None = None,
    strike_price_gte: float | None = None,
    strike_price_lte: float | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    display_underlying = (underlying or "").strip().upper()
    if not display_underlying or limit <= 0:
        return {
            "results": [],
            "truncated": False,
            "source": YFINANCE_OPTIONS_SOURCE,
            "source_note": OPTIONS_DELAY_NOTE,
        }

    ct = contract_type.strip().lower() if isinstance(contract_type, str) and contract_type.strip() else None
    if ct not in (None, "call", "put"):
        return {
            "results": [],
            "truncated": False,
            "source": YFINANCE_OPTIONS_SOURCE,
            "source_note": OPTIONS_DELAY_NOTE,
        }

    ticker = _make_ticker(_yahoo_underlying(display_underlying))
    raw_expirations = getattr(ticker, "options", None) or ()
    expirations = [str(e) for e in raw_expirations if e]
    if expiration_date:
        expirations = [e for e in expirations if e == expiration_date]
    if expiration_date_gte:
        expirations = [e for e in expirations if e >= expiration_date_gte]
    if expiration_date_lte:
        expirations = [e for e in expirations if e <= expiration_date_lte]

    if not expirations:
        return {
            "results": [],
            "truncated": False,
            "source": YFINANCE_OPTIONS_SOURCE,
            "source_note": OPTIONS_DELAY_NOTE,
        }

    collected: list[dict[str, Any]] = []
    truncated = False

    for exp in expirations:
        try:
            chain = ticker.option_chain(exp)
        except ValueError as exc:
            if _is_missing_expiration_error(exc):
                continue
            raise
        sides: list[tuple[str, Any]] = []
        if ct in (None, "call"):
            sides.append(("call", getattr(chain, "calls", None)))
        if ct in (None, "put"):
            sides.append(("put", getattr(chain, "puts", None)))

        for side, df in sides:
            for row in _df_to_records(df):
                strike = _clean_float(row.get("strike"))
                if strike_price_gte is not None and (strike is None or strike < strike_price_gte):
                    continue
                if strike_price_lte is not None and (strike is None or strike > strike_price_lte):
                    continue
                if len(collected) >= limit:
                    truncated = True
                    break
                collected.append(
                    _map_contract_row(
                        row,
                        underlying=display_underlying,
                        expiration_date=exp,
                        contract_type=side,
                    )
                )
            if truncated:
                break
        if truncated:
            break

    return {
        "results": collected,
        "truncated": truncated,
        "source": YFINANCE_OPTIONS_SOURCE,
        "source_note": OPTIONS_DELAY_NOTE,
    }


def _fetch_snapshots_with_errors_sync(
    tickers: list[str],
) -> tuple[list[dict[str, Any]], list[tuple[str, Exception]]]:
    """Fetch snapshots grouped by ``(root, expiry)``, returning ``(rows, failed_contracts)``.

    Missing expirations/contracts yield no row and no error; genuine upstream
    errors (network, rate limit, JSON decode, timeout) are recorded per failed
    contract instead of being silently swallowed.
    """
    grouped: dict[tuple[str, str], list[tuple[str, str, str]]] = defaultdict(list)
    order: list[str] = []
    for raw in tickers:
        occ = to_occ_ticker(raw)
        parsed = parse_occ_ticker(occ)
        if not parsed:
            continue
        root, expiry, side, _strike = parsed
        yf_sym = to_yfinance_contract_symbol(occ)
        grouped[(root, expiry)].append((occ, yf_sym, side))
        order.append(occ)

    if not grouped:
        return [], []

    by_occ: dict[str, dict[str, Any]] = {}
    failed: list[tuple[str, Exception]] = []
    ticker_cache: dict[str, Any] = {}

    for (root, expiry), items in grouped.items():
        if root not in ticker_cache:
            ticker_cache[root] = _make_ticker(_yahoo_underlying(root))
        t = ticker_cache[root]
        try:
            chain = t.option_chain(expiry)
        except Exception as exc:  # noqa: BLE001 — distinguish missing expiry vs upstream failure
            if _is_missing_expiration_error(exc):
                continue
            for occ, _yf_sym, _side in items:
                failed.append((occ, exc))
            continue

        underlying_meta = getattr(chain, "underlying", None)
        side_lookup: dict[str, dict[str, dict[str, Any]]] = {}
        wanted_sides = {side for _, _, side in items}
        for side in wanted_sides:
            df = getattr(chain, "calls" if side == "call" else "puts", None)
            side_lookup[side] = {
                str(r.get("contractSymbol")).strip().upper(): r
                for r in _df_to_records(df)
                if r.get("contractSymbol") and not _is_missing(r.get("contractSymbol"))
            }

        for occ, yf_sym, side in items:
            raw_row = side_lookup.get(side, {}).get(yf_sym)
            if raw_row is not None:
                by_occ[occ] = _map_snapshot_row(
                    raw_row,
                    underlying=root,
                    expiration_date=expiry,
                    contract_type=side,
                    underlying_meta=underlying_meta,
                )

    rows = [by_occ[occ] for occ in order if occ in by_occ]
    return rows, failed


def _fetch_snapshots_sync(tickers: list[str]) -> list[dict[str, Any]]:
    rows, failed = _fetch_snapshots_with_errors_sync(tickers)
    if not rows and failed:
        raise failed[0][1]
    return rows


def _fetch_ohlcv_sync(
    options_ticker: str,
    *,
    from_date: str | None = None,
    to_date: str | None = None,
    interval: str = "1hour",
) -> list[dict[str, Any]]:
    canonical = (interval or "").strip().lower()
    yf_interval = YF_OPTION_INTERVAL_MAP.get(canonical)
    if not yf_interval:
        raise ValueError(f"Unsupported interval: {interval}")
    yf_sym = to_yfinance_contract_symbol(options_ticker)
    if not yf_sym:
        return []

    kwargs: dict[str, Any] = {
        "interval": yf_interval,
        "auto_adjust": False,
        "raise_errors": True,
    }
    if from_date:
        kwargs["start"] = from_date
    if to_date:
        try:
            end_dt = date.fromisoformat(to_date[:10]) + timedelta(days=1)
            kwargs["end"] = end_dt.isoformat()
        except ValueError:
            kwargs["end"] = to_date

    ticker = _make_ticker(yf_sym)
    try:
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=".*raise_errors.*deprecated.*", category=DeprecationWarning)
            df = ticker.history(**kwargs)
    except Exception as exc:  # noqa: BLE001 — only treat explicit missing-prices as empty
        if _is_ticker_missing_error(exc):
            return []
        raise

    if df is None or getattr(df, "empty", True):
        return []

    intraday = canonical in _INTRADAY_INTERVALS
    fmt = "%Y-%m-%d %H:%M:%S" if intraday else "%Y-%m-%d"
    rows: list[dict[str, Any]] = []
    for idx, rec in df.iterrows():
        if isinstance(idx, datetime):
            dt = idx.astimezone(_ET) if idx.tzinfo is not None else idx.replace(tzinfo=_ET)
            date_str = dt.strftime(fmt)
        else:
            date_str = str(idx)[:10]
        close = _clean_float(rec.get("Close"))
        if close is None:
            continue
        rows.append({
            "date": date_str,
            "open": _clean_float(rec.get("Open")),
            "high": _clean_float(rec.get("High")),
            "low": _clean_float(rec.get("Low")),
            "close": close,
            "volume": _clean_int(rec.get("Volume")),
        })
    return rows


# ---------------------------------------------------------------------------
# MarketIntelSource implementation
# ---------------------------------------------------------------------------


class YFinanceOptionsMarketIntelSource:
    """``MarketIntelSource`` serving options via yfinance when LangAlpha Data is absent.

    Non-options methods (short interest, short volume, float, movers) preserve
    the unconfigured behavior so callers do not mistake missing data for zero
    market activity.
    """

    default_name = YFINANCE_OPTIONS_SOURCE

    async def get_options_expirations(
        self,
        underlying: str,
        *,
        expiration_date_gte: str | None = None,
        expiration_date_lte: str | None = None,
    ) -> list[str]:
        return await asyncio.to_thread(
            _fetch_expirations_sync,
            underlying,
            expiration_date_gte=expiration_date_gte,
            expiration_date_lte=expiration_date_lte,
        )

    async def get_options_chain(
        self, underlying: str, user_id: str | None = None, **filters: Any
    ) -> dict[str, Any]:
        del user_id
        return await asyncio.to_thread(
            _fetch_chain_sync,
            underlying,
            contract_type=filters.get("contract_type"),
            expiration_date=filters.get("expiration_date"),
            expiration_date_gte=filters.get("expiration_date_gte"),
            expiration_date_lte=filters.get("expiration_date_lte"),
            strike_price_gte=filters.get("strike_price_gte"),
            strike_price_lte=filters.get("strike_price_lte"),
            limit=int(filters.get("limit", 50)),
        )

    async def get_options_snapshot(
        self, tickers: list[str], user_id: str | None = None
    ) -> list[dict[str, Any]]:
        del user_id
        return await asyncio.to_thread(_fetch_snapshots_sync, list(tickers))

    async def get_options_snapshot_with_errors(
        self, tickers: list[str]
    ) -> tuple[list[dict[str, Any]], list[tuple[str, Exception]]]:
        return await asyncio.to_thread(_fetch_snapshots_with_errors_sync, list(tickers))

    async def get_options_ohlcv(
        self,
        options_ticker: str,
        from_date: str | None = None,
        to_date: str | None = None,
        interval: str = "1hour",
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        del user_id
        return await asyncio.to_thread(
            _fetch_ohlcv_sync,
            options_ticker,
            from_date=from_date,
            to_date=to_date,
            interval=interval,
        )

    async def get_short_interest(
        self,
        symbol: str,
        limit: int = 500,
        sort: str = "settlement_date.asc",
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        del symbol, limit, sort, user_id
        return []

    async def get_short_volume(
        self,
        symbol: str,
        limit: int = 500,
        sort: str = "date.asc",
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        del symbol, limit, sort, user_id
        return []

    async def get_float_shares(
        self, symbol: str, user_id: str | None = None
    ) -> dict[str, Any]:
        del symbol, user_id
        return {}

    async def get_movers(
        self, direction: str = "gainers", user_id: str | None = None
    ) -> list[MoverRow]:
        del direction, user_id
        raise RuntimeError(
            "Market movers data is not available (no MarketIntelSource configured)."
        )

    async def close(self) -> None:
        pass
